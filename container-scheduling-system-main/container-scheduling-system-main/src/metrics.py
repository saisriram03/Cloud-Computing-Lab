"""Per-step metric evaluation, summary aggregation, and CSV export.

Designed so both simulated runs (Phase 1–2) and real Kubernetes runs (Phase 4)
write the exact same CSV schema and can share plotting/analysis scripts.
"""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from src.interference import PairKey, total_placement_interference
from src.model import compute_migration_stats

CSV_FIELDS = (
    "step",
    "method",
    "seed",
    "num_containers",
    "num_nodes",
    "nodes_used",
    "total_interference",
    "migration_count",
    "migration_cost",
    "overloaded_nodes",
    "over_headroom_nodes",
    "reoptimized",
    "solve_time_sec",
    "status",
)


@dataclass
class StepMetric:
    """Metrics recorded at a single time step."""

    step: int
    method: str
    seed: int
    num_containers: int
    num_nodes: int
    nodes_used: int
    total_interference: float
    migration_count: int
    migration_cost: float
    overloaded_nodes: int
    over_headroom_nodes: int
    reoptimized: bool
    solve_time_sec: float
    status: str


def count_overloaded_nodes(
    placement: Mapping[str, str],
    containers: Mapping[str, Mapping[str, Any]],
    nodes: Mapping[str, Mapping[str, float]],
    capacity_ratio: float = 1.0,
    tol: float = 1e-6,
) -> int:
    """Count nodes whose total CPU or memory demand exceeds `capacity_ratio * logical_cap`."""
    load_cpu = {m: 0.0 for m in nodes}
    load_mem = {m: 0.0 for m in nodes}
    for c, m in placement.items():
        if m in load_cpu:
            load_cpu[m] += float(containers[c]["cpu"])
            load_mem[m] += float(containers[c]["mem"])

    overloaded = 0
    for m, cap in nodes.items():
        if (
            load_cpu[m] > capacity_ratio * float(cap["cpu"]) + tol
            or load_mem[m] > capacity_ratio * float(cap["mem"]) + tol
        ):
            overloaded += 1
    return overloaded


def evaluate_step(
    step: int,
    method: str,
    seed: int,
    placement: Mapping[str, str],
    old_placement: Optional[Mapping[str, str]],
    containers: Mapping[str, Mapping[str, Any]],
    nodes: Mapping[str, Mapping[str, float]],
    pairwise_interference: Mapping[PairKey, float],
    headroom_ratio: float,
    mem_unit_mib: float,
    reoptimized: bool,
    solve_time_sec: float,
    status: str,
) -> StepMetric:
    """Compute all required metrics for one step."""
    nodes_used = len(set(placement.values()))
    interference = total_placement_interference(placement, pairwise_interference)
    mig_count, mig_cost = compute_migration_stats(
        old_placement, placement, containers, mem_unit_mib=mem_unit_mib
    )
    overloaded = count_overloaded_nodes(placement, containers, nodes, capacity_ratio=1.0)
    over_headroom = count_overloaded_nodes(
        placement, containers, nodes, capacity_ratio=headroom_ratio
    )

    return StepMetric(
        step=step,
        method=method,
        seed=seed,
        num_containers=len(containers),
        num_nodes=len(nodes),
        nodes_used=nodes_used,
        total_interference=round(interference, 6),
        migration_count=mig_count,
        migration_cost=round(mig_cost, 6),
        overloaded_nodes=overloaded,
        over_headroom_nodes=over_headroom,
        reoptimized=reoptimized,
        solve_time_sec=round(float(solve_time_sec), 6),
        status=status,
    )


def save_metrics_csv(records: Iterable[StepMetric], path: str | Path) -> Path:
    """Write a sequence of `StepMetric` records to CSV."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for rec in records:
            writer.writerow(asdict(rec))
    return out_path


def load_metrics_csv(path: str | Path) -> List[Dict[str, str]]:
    """Read back rows written by `save_metrics_csv`."""
    with Path(path).open("r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def summarize_run(records: Sequence[StepMetric]) -> Dict[str, float]:
    """Compute aggregate summary statistics over one simulation or cluster run."""
    if not records:
        return {}

    n = len(records)
    reopt_times = [r.solve_time_sec for r in records if r.reoptimized]
    return {
        "steps": float(n),
        "mean_nodes_used": sum(r.nodes_used for r in records) / n,
        "mean_interference": sum(r.total_interference for r in records) / n,
        "total_migrations": float(sum(r.migration_count for r in records)),
        "total_migration_cost": sum(r.migration_cost for r in records),
        "total_overloaded_node_steps": float(sum(r.overloaded_nodes for r in records)),
        "total_over_headroom_node_steps": float(sum(r.over_headroom_nodes for r in records)),
        "reoptimizations": float(len(reopt_times)),
        "mean_solve_time_sec": (sum(reopt_times) / len(reopt_times)) if reopt_times else 0.0,
        "max_solve_time_sec": max(reopt_times) if reopt_times else 0.0,
    }
