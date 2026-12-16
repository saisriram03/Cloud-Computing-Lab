"""Configuration loader and cluster-scaling helpers."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"


def load_config(path: Optional[str | Path] = None) -> Dict[str, Any]:
    """Load YAML configuration from `path` (defaults to repo-root `config.yaml`)."""
    cfg_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    with cfg_path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def build_nodes(
    config: Dict[str, Any],
    num_containers: Optional[int] = None,
    num_nodes: Optional[int] = None,
    node_cpu: Optional[float] = None,
    node_mem_mib: Optional[float] = None,
    use_kind_nodes: bool = False,
) -> Dict[str, Dict[str, float]]:
    """Build a dictionary of `{node_name: {'cpu': float, 'mem': float}}`.

    Resolution order:
    1. If `use_kind_nodes=True`, return the explicit `cluster.kind_nodes` map.
    2. If `num_nodes` is provided explicitly, create `num_nodes` simulated nodes
       with `node_cpu` / `node_mem_mib` (falling back to config defaults).
    3. If `num_containers` matches an entry in `cluster.scales`, use that per-scale config.
    4. Otherwise, apply `cluster.auto_scale`:
       `max(min_nodes, ceil(num_containers / containers_per_node))`.
    """
    cluster_cfg = config["cluster"]

    if use_kind_nodes:
        return {
            name: {"cpu": float(spec["cpu"]), "mem": float(spec["mem_mib"])}
            for name, spec in cluster_cfg["kind_nodes"].items()
        }

    default_cpu = float(cluster_cfg.get("default_node_cpu", 4.0))
    default_mem = float(cluster_cfg.get("default_node_mem_mib", 4096.0))

    if num_nodes is not None:
        count = int(num_nodes)
        cpu = float(node_cpu if node_cpu is not None else default_cpu)
        mem = float(node_mem_mib if node_mem_mib is not None else default_mem)
    else:
        n_containers = int(
            num_containers
            if num_containers is not None
            else config["simulation"]["num_containers"]
        )
        scales = cluster_cfg.get("scales", {})
        scale_spec = scales.get(n_containers) or scales.get(str(n_containers))

        if scale_spec is not None:
            count = int(scale_spec["num_nodes"])
            cpu = float(node_cpu if node_cpu is not None else scale_spec["cpu"])
            mem = float(node_mem_mib if node_mem_mib is not None else scale_spec["mem_mib"])
        else:
            auto = cluster_cfg["auto_scale"]
            min_nodes = int(auto.get("min_nodes", 3))
            per_node = float(auto.get("containers_per_node", 3.5))
            count = max(min_nodes, math.ceil(n_containers / per_node))
            cpu = float(node_cpu if node_cpu is not None else auto.get("cpu", default_cpu))
            mem = float(node_mem_mib if node_mem_mib is not None else auto.get("mem_mib", default_mem))

    if count < 1:
        raise ValueError("Cluster must have at least 1 node.")

    return {f"node-{i}": {"cpu": cpu, "mem": mem} for i in range(count)}
