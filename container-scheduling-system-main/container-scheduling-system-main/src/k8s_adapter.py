"""Kubernetes API adapter for real-cluster monitoring, placement, and migration (Phase 4).

Responsibilities:
- Deploy stateless workload Deployments (`replicas=1`, explicit CPU/memory requests & limits).
- Read live pod CPU & memory usage from Kubernetes `metrics-server` (`metrics.k8s.io/v1beta1`),
  falling back to configured requests if a freshly restarted pod has not yet been scraped.
- Apply placements and trigger migrations by patching each Deployment's
  `spec.template.spec.nodeSelector["kubernetes.io/hostname"]`.
- Update running pods' synthetic CPU/memory targets dynamically without pod restarts
  by writing `/tmp/target_load.json` via `kubectl exec`.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

APP_LABEL_KEY = "app.kubernetes.io/part-of"
APP_LABEL_VAL = "placement-study"
PROFILE_LABEL_KEY = "placement/profile"
WORKLOAD_LABEL_KEY = "placement/workload"


def parse_k8s_cpu(raw: str) -> float:
    """Convert a Kubernetes CPU quantity string (e.g., '250m', '500000000n', '1.5') to cores."""
    s = str(raw).strip()
    if not s:
        return 0.0
    if s.endswith("n"):
        return float(s[:-1]) / 1e9
    if s.endswith("u"):
        return float(s[:-1]) / 1e6
    if s.endswith("m"):
        return float(s[:-1]) / 1e3
    return float(s)


def parse_k8s_mem_mib(raw: str) -> float:
    """Convert a Kubernetes memory quantity string (e.g., '256Mi', '131072Ki', '1Gi') to MiB."""
    s = str(raw).strip()
    if not s:
        return 0.0
    units = [
        ("Ki", 1.0 / 1024.0),
        ("Mi", 1.0),
        ("Gi", 1024.0),
        ("Ti", 1024.0 * 1024.0),
        ("K", 1000.0 / (1024.0 * 1024.0)),
        ("k", 1000.0 / (1024.0 * 1024.0)),
        ("M", (1000.0 ** 2) / (1024.0 * 1024.0)),
        ("G", (1000.0 ** 3) / (1024.0 * 1024.0)),
    ]
    for suffix, mult in units:
        if s.endswith(suffix):
            return float(s[: -len(suffix)]) * mult
    return float(s) / (1024.0 * 1024.0)


def build_deployment_manifest(
    name: str,
    profile: str,
    cpu_cores: float,
    mem_mib: float,
    image: str = "placement-workload:v1",
    target_node: Optional[str] = None,
    cpu_limit_cores: float = 1.5,
    mem_limit_mib: int = 1024,
) -> Dict[str, Any]:
    """Build a Kubernetes Deployment dict (`replicas=1`, explicit requests & limits)."""
    req_cpu_m = max(50, int(round(cpu_cores * 1000)))
    req_mem_mi = max(32, int(round(mem_mib)))
    lim_cpu_m = max(req_cpu_m, int(round(cpu_limit_cores * 1000)))
    lim_mem_mi = max(req_mem_mi + 64, int(mem_limit_mib))

    pod_spec: Dict[str, Any] = {
        "terminationGracePeriodSeconds": 2,
        "containers": [
            {
                "name": "workload",
                "image": image,
                "imagePullPolicy": "IfNotPresent",
                "env": [
                    {"name": "WORKLOAD_NAME", "value": name},
                    {"name": "CPU_CORES", "value": f"{cpu_cores:.3f}"},
                    {"name": "MEM_MIB", "value": f"{int(round(mem_mib))}"},
                ],
                "resources": {
                    "requests": {
                        "cpu": f"{req_cpu_m}m",
                        "memory": f"{req_mem_mi}Mi",
                    },
                    "limits": {
                        "cpu": f"{lim_cpu_m}m",
                        "memory": f"{lim_mem_mi}Mi",
                    },
                },
            }
        ],
    }
    if target_node:
        pod_spec["nodeSelector"] = {"kubernetes.io/hostname": target_node}

    labels = {
        APP_LABEL_KEY: APP_LABEL_VAL,
        WORKLOAD_LABEL_KEY: name,
        PROFILE_LABEL_KEY: profile,
    }
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": name,
            "labels": labels,
        },
        "spec": {
            "replicas": 1,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": {WORKLOAD_LABEL_KEY: name}},
            "template": {
                "metadata": {"labels": labels},
                "spec": pod_spec,
            },
        },
    }


class K8sAdapter:
    """Adapter wrapping the official Kubernetes Python client for a kind cluster."""

    def __init__(
        self,
        namespace: str = "placement-workloads",
        core_api: Any = None,
        apps_api: Any = None,
        custom_api: Any = None,
    ):
        self.namespace = namespace
        if core_api is not None and apps_api is not None and custom_api is not None:
            self.core_api = core_api
            self.apps_api = apps_api
            self.custom_api = custom_api
        else:
            from kubernetes import client, config as k8s_config

            k8s_config.load_kube_config()
            self.core_api = client.CoreV1Api()
            self.apps_api = client.AppsV1Api()
            self.custom_api = client.CustomObjectsApi()

    def ensure_namespace(self) -> None:
        """Create the workload namespace if it does not already exist."""
        from kubernetes.client import V1Namespace, V1ObjectMeta
        from kubernetes.client.exceptions import ApiException

        try:
            self.core_api.read_namespace(self.namespace)
        except ApiException as exc:
            if exc.status == 404:
                self.core_api.create_namespace(
                    V1Namespace(metadata=V1ObjectMeta(name=self.namespace))
                )
            else:
                raise

    def list_worker_nodes(self) -> List[str]:
        """Return sorted names of Ready worker nodes (excluding control-plane)."""
        nodes = self.core_api.list_node().items
        workers: List[str] = []
        for n in nodes:
            labels = n.metadata.labels or {}
            if "node-role.kubernetes.io/control-plane" in labels:
                continue
            workers.append(n.metadata.name)
        return sorted(workers)

    def deploy_workloads(
        self,
        workloads: Mapping[str, Mapping[str, Any]],
        initial_placement: Optional[Mapping[str, str]] = None,
        image: str = "placement-workload:v1",
    ) -> None:
        """Create or replace Deployments for all workloads in `self.namespace`."""
        from kubernetes.client.exceptions import ApiException

        self.ensure_namespace()
        for name, spec in workloads.items():
            node = initial_placement.get(name) if initial_placement else None
            body = build_deployment_manifest(
                name=name,
                profile=str(spec.get("profile", "mixed")),
                cpu_cores=float(spec["cpu"]),
                mem_mib=float(spec["mem"]),
                image=image,
                target_node=node,
            )
            try:
                self.apps_api.read_namespaced_deployment(name, self.namespace)
                self.apps_api.replace_namespaced_deployment(name, self.namespace, body)
            except ApiException as exc:
                if exc.status == 404:
                    self.apps_api.create_namespaced_deployment(self.namespace, body)
                else:
                    raise

    def delete_all_workloads(self) -> None:
        """Delete all Deployments created by this study in `self.namespace`."""
        deps = self.apps_api.list_namespaced_deployment(
            self.namespace, label_selector=f"{APP_LABEL_KEY}={APP_LABEL_VAL}"
        ).items
        for d in deps:
            self.apps_api.delete_namespaced_deployment(d.metadata.name, self.namespace)

    def get_current_placement(self) -> Dict[str, str]:
        """Return `{workload_name: node_name}` for all currently scheduled Running pods."""
        pods = self.core_api.list_namespaced_pod(
            self.namespace, label_selector=f"{APP_LABEL_KEY}={APP_LABEL_VAL}"
        ).items
        placement: Dict[str, str] = {}
        for pod in pods:
            if pod.metadata.deletion_timestamp is not None:
                continue
            wl = (pod.metadata.labels or {}).get(WORKLOAD_LABEL_KEY)
            node = pod.spec.node_name if pod.spec else None
            if wl and node and pod.status.phase in ("Running", "Pending"):
                placement[wl] = node
        return placement

    def get_live_usage(
        self,
        fallback_demands: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> Tuple[Dict[str, Dict[str, Any]], int]:
        """Read live CPU (cores) and memory (MiB) usage from Kubernetes metrics-server.

        Returns `(usage_by_workload, measured_count)` where `measured_count` is how many
        workloads had a fresh live sample from `metrics.k8s.io/v1beta1`. Any workload
        without a live metric yet (e.g., immediately after pod restart) falls back to
        `fallback_demands` so the controller never sees spurious zeros.
        """
        pods = self.core_api.list_namespaced_pod(
            self.namespace, label_selector=f"{APP_LABEL_KEY}={APP_LABEL_VAL}"
        ).items
        pod_to_wl: Dict[str, str] = {}
        wl_profiles: Dict[str, str] = {}
        for pod in pods:
            if pod.metadata.deletion_timestamp is not None:
                continue
            labels = pod.metadata.labels or {}
            wl = labels.get(WORKLOAD_LABEL_KEY)
            if wl:
                pod_to_wl[pod.metadata.name] = wl
                wl_profiles[wl] = labels.get(PROFILE_LABEL_KEY, "mixed")

        measured: Dict[str, Dict[str, Any]] = {}
        try:
            resp = self.custom_api.list_namespaced_custom_object(
                group="metrics.k8s.io",
                version="v1beta1",
                namespace=self.namespace,
                plural="pods",
            )
            for item in resp.get("items", []):
                pod_name = item["metadata"]["name"]
                wl = pod_to_wl.get(pod_name)
                if not wl:
                    continue
                cpu_total = sum(
                    parse_k8s_cpu(c["usage"]["cpu"]) for c in item.get("containers", [])
                )
                mem_total = sum(
                    parse_k8s_mem_mib(c["usage"]["memory"]) for c in item.get("containers", [])
                )
                measured[wl] = {
                    "cpu": round(max(0.01, cpu_total), 4),
                    "mem": round(max(8.0, mem_total), 2),
                    "profile": wl_profiles.get(wl, "mixed"),
                    "source": "metrics-server",
                }
        except Exception as exc:
            logger.warning("metrics-server query failed (%s); falling back to demands.", exc)

        result: Dict[str, Dict[str, Any]] = {}
        all_wls = set(wl_profiles.keys()) | (set(fallback_demands.keys()) if fallback_demands else set())
        for wl in sorted(all_wls):
            if wl in measured:
                result[wl] = measured[wl]
            elif fallback_demands and wl in fallback_demands:
                fb = fallback_demands[wl]
                result[wl] = {
                    "cpu": float(fb["cpu"]),
                    "mem": float(fb["mem"]),
                    "profile": str(fb.get("profile", wl_profiles.get(wl, "mixed"))),
                    "source": "fallback",
                }
        return result, len(measured)

    def apply_placement(
        self,
        target_placement: Mapping[str, str],
        current_placement: Optional[Mapping[str, str]] = None,
    ) -> List[str]:
        """Patch Deployment `nodeSelector` for every workload whose target node changed.

        Returns the list of migrated workload names.
        """
        migrated: List[str] = []
        for wl, target_node in target_placement.items():
            if current_placement is not None and current_placement.get(wl) == target_node:
                continue
            patch_body = {
                "spec": {
                    "template": {
                        "spec": {
                            "nodeSelector": {
                                "kubernetes.io/hostname": target_node,
                            }
                        }
                    }
                }
            }
            self.apps_api.patch_namespaced_deployment(wl, self.namespace, patch_body)
            migrated.append(wl)
            logger.info("Patched Deployment %s -> nodeSelector=%s", wl, target_node)
        return migrated

    def wait_for_placement_ready(
        self,
        expected_placement: Mapping[str, str],
        timeout_sec: float = 90.0,
        poll_interval: float = 1.5,
    ) -> bool:
        """Wait until every workload has 1 Running Ready pod on its expected node."""
        deadline = time.perf_counter() + timeout_sec
        while time.perf_counter() < deadline:
            pods = self.core_api.list_namespaced_pod(
                self.namespace, label_selector=f"{APP_LABEL_KEY}={APP_LABEL_VAL}"
            ).items
            ready_map: Dict[str, str] = {}
            for pod in pods:
                if pod.metadata.deletion_timestamp is not None:
                    continue
                wl = (pod.metadata.labels or {}).get(WORKLOAD_LABEL_KEY)
                node = pod.spec.node_name if pod.spec else None
                conds = pod.status.conditions or []
                is_ready = any(c.type == "Ready" and c.status == "True" for c in conds)
                if wl and node and pod.status.phase == "Running" and is_ready:
                    ready_map[wl] = node

            if all(ready_map.get(wl) == node for wl, node in expected_placement.items()):
                return True
            time.sleep(poll_interval)

        logger.warning("Timed out waiting for placement readiness after %.1fs", timeout_sec)
        return False

    def push_live_targets(self, targets: Mapping[str, Mapping[str, Any]]) -> None:
        """Update `/tmp/target_load.json` inside running pods in parallel without restarts."""
        pods = self.core_api.list_namespaced_pod(
            self.namespace, label_selector=f"{APP_LABEL_KEY}={APP_LABEL_VAL}"
        ).items
        wl_to_pod: Dict[str, str] = {}
        for pod in pods:
            if pod.metadata.deletion_timestamp is not None:
                continue
            wl = (pod.metadata.labels or {}).get(WORKLOAD_LABEL_KEY)
            if wl and pod.status.phase == "Running":
                wl_to_pod[wl] = pod.metadata.name

        def _push_one(item: Tuple[str, Mapping[str, Any]]) -> None:
            wl, spec = item
            pod_name = wl_to_pod.get(wl)
            if not pod_name:
                return
            payload = json.dumps({"cpu": float(spec["cpu"]), "mem": float(spec["mem"])})
            cmd = [
                "kubectl", "-n", self.namespace, "exec", pod_name, "--",
                "sh", "-c", f"printf '%s' '{payload}' > /tmp/target_load.json",
            ]
            subprocess.run(cmd, capture_output=True, text=True, check=False)

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(targets)))) as pool:
            list(pool.map(_push_one, targets.items()))

    def get_pod_throughput(self) -> Dict[str, Dict[str, float]]:
        """Read actual achieved CPU throughput (`/tmp/throughput.json`) from running pods."""
        pods = self.core_api.list_namespaced_pod(
            self.namespace, label_selector=f"{APP_LABEL_KEY}={APP_LABEL_VAL}"
        ).items
        wl_to_pod: Dict[str, str] = {}
        for pod in pods:
            if pod.metadata.deletion_timestamp is not None:
                continue
            wl = (pod.metadata.labels or {}).get(WORKLOAD_LABEL_KEY)
            if wl and pod.status.phase == "Running":
                wl_to_pod[wl] = pod.metadata.name

        def _read_one(item: Tuple[str, str]) -> Tuple[str, Optional[Dict[str, float]]]:
            wl, pod_name = item
            cmd = [
                "kubectl", "-n", self.namespace, "exec", pod_name, "--",
                "cat", "/tmp/throughput.json",
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0 or not proc.stdout.strip():
                return wl, None
            try:
                data = json.loads(proc.stdout.strip())
                return wl, {
                    "ops_per_sec": float(data.get("ops_per_sec", 0.0)),
                    "ops_per_core": float(data.get("ops_per_core", 0.0)),
                }
            except Exception:
                return wl, None

        results: Dict[str, Dict[str, float]] = {}
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(wl_to_pod)))) as pool:
            for wl, val in pool.map(_read_one, wl_to_pod.items()):
                if val is not None:
                    results[wl] = val
        return results
