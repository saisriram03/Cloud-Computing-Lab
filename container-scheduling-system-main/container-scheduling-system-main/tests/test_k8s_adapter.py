"""Unit tests for Kubernetes adapter parsing, Deployment manifests, and controller loop."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.baselines import make_placer
from src.config import load_config
from src.controller import PlacementController
from src.k8s_adapter import (
    APP_LABEL_KEY,
    APP_LABEL_VAL,
    PROFILE_LABEL_KEY,
    WORKLOAD_LABEL_KEY,
    K8sAdapter,
    build_deployment_manifest,
    parse_k8s_cpu,
    parse_k8s_mem_mib,
)


def test_parse_k8s_resource_quantities():
    assert parse_k8s_cpu("250m") == pytest.approx(0.25)
    assert parse_k8s_cpu("500000000n") == pytest.approx(0.5)
    assert parse_k8s_cpu("1.5") == pytest.approx(1.5)

    assert parse_k8s_mem_mib("256Mi") == pytest.approx(256.0)
    assert parse_k8s_mem_mib("131072Ki") == pytest.approx(128.0)
    assert parse_k8s_mem_mib("1Gi") == pytest.approx(1024.0)


def test_build_deployment_manifest_has_requests_limits_and_node_selector():
    dep = build_deployment_manifest(
        name="c0",
        profile="cpu-heavy",
        cpu_cores=0.8,
        mem_mib=256.0,
        target_node="kind-worker",
    )
    assert dep["spec"]["replicas"] == 1
    pod_spec = dep["spec"]["template"]["spec"]
    assert pod_spec["nodeSelector"] == {"kubernetes.io/hostname": "kind-worker"}
    res = pod_spec["containers"][0]["resources"]
    assert res["requests"]["cpu"] == "800m"
    assert res["requests"]["memory"] == "256Mi"
    assert "cpu" in res["limits"] and "memory" in res["limits"]


def _make_mock_adapter(live_metrics_by_step):
    """Create a mocked K8sAdapter backed by in-memory pod & metrics-server state."""
    core_api = MagicMock()
    apps_api = MagicMock()
    custom_api = MagicMock()
    adapter = K8sAdapter(
        namespace="placement-workloads",
        core_api=core_api,
        apps_api=apps_api,
        custom_api=custom_api,
    )

    state = {"step": 0, "placement": {"c0": "kind-worker", "c1": "kind-worker"}}

    def list_pods(namespace, label_selector=None):
        items = []
        for wl, node in state["placement"].items():
            items.append(
                SimpleNamespace(
                    metadata=SimpleNamespace(
                        name=f"{wl}-pod",
                        deletion_timestamp=None,
                        labels={
                            APP_LABEL_KEY: APP_LABEL_VAL,
                            WORKLOAD_LABEL_KEY: wl,
                            PROFILE_LABEL_KEY: "cpu-heavy",
                        },
                    ),
                    spec=SimpleNamespace(node_name=node),
                    status=SimpleNamespace(
                        phase="Running",
                        conditions=[SimpleNamespace(type="Ready", status="True")],
                    ),
                )
            )
        return SimpleNamespace(items=items)

    def list_metrics(group, version, namespace, plural):
        cur = live_metrics_by_step[min(state["step"], len(live_metrics_by_step) - 1)]
        return {
            "items": [
                {
                    "metadata": {"name": f"{wl}-pod"},
                    "containers": [
                        {
                            "name": "workload",
                            "usage": {
                                "cpu": f"{int(spec['cpu'] * 1000)}m",
                                "memory": f"{int(spec['mem'])}Mi",
                            },
                        }
                    ],
                }
                for wl, spec in cur.items()
            ]
        }

    def patch_dep(name, namespace, body):
        node = body["spec"]["template"]["spec"]["nodeSelector"]["kubernetes.io/hostname"]
        state["placement"][name] = node

    core_api.list_namespaced_pod.side_effect = list_pods
    custom_api.list_namespaced_custom_object.side_effect = list_metrics
    apps_api.patch_namespaced_deployment.side_effect = patch_dep
    adapter.push_live_targets = MagicMock()
    return adapter, state, apps_api


def test_controller_reads_metrics_and_patches_node_selector_on_change():
    cfg = load_config()
    schedule = [
        {"c0": {"cpu": 0.4, "mem": 256.0}, "c1": {"cpu": 0.4, "mem": 256.0}},
        # Identical demands -> should skip re-optimization (0 patches)
        {"c0": {"cpu": 0.4, "mem": 256.0}, "c1": {"cpu": 0.4, "mem": 256.0}},
        # Huge demand spike exceeding single-node headroom (2.0 + 2.0 = 4.0 > 3.2) -> must migrate one
        {"c0": {"cpu": 2.0, "mem": 256.0}, "c1": {"cpu": 2.0, "mem": 512.0}},
    ]
    adapter, state, apps_api = _make_mock_adapter(schedule)
    ctrl = PlacementController(adapter=adapter, placer=make_placer("ilp_full", cfg), config=cfg)

    m0, _ = ctrl.step(step_idx=0)
    assert m0.reoptimized is True
    assert m0.overloaded_nodes == 0

    state["step"] = 1
    m1, mig1 = ctrl.step(step_idx=1)
    assert m1.reoptimized is False
    assert mig1 == []
    assert m1.migration_count == 0

    state["step"] = 2
    m2, mig2 = ctrl.step(step_idx=2)
    assert m2.reoptimized is True
    assert len(mig2) == 1
    # Memory-proportional migration cost: must migrate c0 (256 MiB) rather than c1 (512 MiB)
    assert mig2 == ["c0"]
    assert m2.migration_count == 1
    assert state["placement"]["c0"] != state["placement"]["c1"]
    assert apps_api.patch_namespaced_deployment.called
