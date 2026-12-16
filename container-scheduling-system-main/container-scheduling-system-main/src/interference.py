"""Pairwise interference estimation for co-located containers.

Supports two switchable sources configured via `config.yaml`:
1. "matrix": loads pairwise penalties from a JSON file (measured in Phase 3 or test fixture).
2. "proxy": estimates pairwise contention from how close two containers' combined CPU
   or memory usage gets to the node logical capacity.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

PairKey = Tuple[str, str]
REPO_ROOT = Path(__file__).resolve().parent.parent


def load_interference_matrix(path: str | Path) -> Dict[str, Any]:
    """Load a pairwise interference JSON file.

    Supported JSON formats:
    - {"mode": "by_profile" | "by_id", "pairs": {"a|b": float, ...}}
    - Nested dict: {"mode": "...", "matrix": {"a": {"b": float}}}
    """
    matrix_path = Path(path)
    if not matrix_path.is_absolute():
        matrix_path = REPO_ROOT / matrix_path
    with matrix_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _lookup_matrix_penalty(matrix_data: Mapping[str, Any], key_a: str, key_b: str) -> float:
    """Look up a symmetric pairwise penalty from loaded matrix JSON data."""
    if "pairs" in matrix_data:
        pairs = matrix_data["pairs"]
        for candidate in (f"{key_a}|{key_b}", f"{key_b}|{key_a}"):
            if candidate in pairs:
                return float(pairs[candidate])
        return 0.0

    if "matrix" in matrix_data:
        mat = matrix_data["matrix"]
        if key_a in mat and key_b in mat[key_a]:
            return float(mat[key_a][key_b])
        if key_b in mat and key_a in mat[key_b]:
            return float(mat[key_b][key_a])
        return 0.0

    raise ValueError("Interference JSON must contain either a 'pairs' or 'matrix' key.")


def compute_matrix_interference(
    containers: Mapping[str, Mapping[str, Any]],
    matrix_data: Mapping[str, Any],
) -> Dict[PairKey, float]:
    """Build `{(c_a, c_b): penalty}` for all unordered container pairs from a JSON matrix."""
    mode = matrix_data.get("mode", "by_profile")
    penalties: Dict[PairKey, float] = {}

    for a, b in itertools.combinations(containers.keys(), 2):
        if mode == "by_id":
            key_a, key_b = a, b
        else:
            key_a = str(containers[a].get("profile", a))
            key_b = str(containers[b].get("profile", b))
        penalties[(a, b)] = max(0.0, _lookup_matrix_penalty(matrix_data, key_a, key_b))

    return penalties


def compute_proxy_interference(
    containers: Mapping[str, Mapping[str, Any]],
    nodes: Mapping[str, Mapping[str, float]],
    threshold_ratio: float = 0.30,
    max_penalty: float = 3.0,
) -> Dict[PairKey, float]:
    """Estimate pairwise contention from combined CPU and memory pressure.

    For each pair (a, b), compute the combined CPU and memory fraction relative to
    the reference node capacity (minimum across cluster nodes so heterogeneous nodes
    are handled conservatively). When the dominant resource fraction exceeds
    `threshold_ratio`, penalty grows linearly up to `max_penalty` at 100% capacity.
    """
    if not nodes:
        raise ValueError("Nodes mapping cannot be empty.")

    ref_cpu = min(float(spec["cpu"]) for spec in nodes.values())
    ref_mem = min(float(spec["mem"]) for spec in nodes.values())
    denom = max(1e-9, 1.0 - threshold_ratio)

    penalties: Dict[PairKey, float] = {}
    for a, b in itertools.combinations(containers.keys(), 2):
        cpu_ratio = (float(containers[a]["cpu"]) + float(containers[b]["cpu"])) / ref_cpu
        mem_ratio = (float(containers[a]["mem"]) + float(containers[b]["mem"])) / ref_mem
        pressure = max(cpu_ratio, mem_ratio)

        if pressure <= threshold_ratio:
            penalty = 0.0
        else:
            excess = min(1.0, (pressure - threshold_ratio) / denom)
            penalty = round(max_penalty * excess, 6)

        penalties[(a, b)] = penalty

    return penalties


class InterferenceEstimator:
    """Config-driven pairwise interference provider (switchable: 'matrix' or 'proxy')."""

    def __init__(self, config: Mapping[str, Any]):
        inter_cfg = config.get("interference", {})
        self.source: str = str(inter_cfg.get("source", "proxy")).lower()
        if self.source not in ("proxy", "matrix"):
            raise ValueError(f"Unknown interference source: {self.source!r}. Use 'proxy' or 'matrix'.")

        proxy_cfg = inter_cfg.get("proxy", {})
        self.threshold_ratio: float = float(proxy_cfg.get("threshold_ratio", 0.30))
        self.max_penalty: float = float(proxy_cfg.get("max_penalty", 3.0))

        self.matrix_data: Optional[Dict[str, Any]] = None
        if self.source == "matrix":
            matrix_path = inter_cfg.get("matrix_path")
            if not matrix_path:
                raise ValueError("interference.matrix_path must be set when source == 'matrix'.")
            self.matrix_data = load_interference_matrix(matrix_path)

    def estimate(
        self,
        containers: Mapping[str, Mapping[str, Any]],
        nodes: Mapping[str, Mapping[str, float]],
    ) -> Dict[PairKey, float]:
        """Return pairwise interference dict `{(c_a, c_b): penalty}` for current demands."""
        if self.source == "matrix":
            assert self.matrix_data is not None
            return compute_matrix_interference(containers, self.matrix_data)
        return compute_proxy_interference(
            containers,
            nodes,
            threshold_ratio=self.threshold_ratio,
            max_penalty=self.max_penalty,
        )


def total_placement_interference(
    placement: Mapping[str, str],
    pairwise_interference: Mapping[PairKey, float],
) -> float:
    """Compute sum of interference penalties over all pairs placed on the same node."""
    total = 0.0
    for (a, b), penalty in pairwise_interference.items():
        if penalty > 0.0 and a in placement and b in placement and placement[a] == placement[b]:
            total += float(penalty)
    return total
