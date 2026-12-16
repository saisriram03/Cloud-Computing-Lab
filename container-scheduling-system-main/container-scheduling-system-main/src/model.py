"""Integer Linear Programming (ILP) container placement model using PuLP 2.9.0.

Refactored and extended from the starter prototype `ilp_placement.py` with:
- Logical node capacities and configurable headroom limit (default 80%).
- Linearized pairwise interference penalty (`same[i][m] >= x[a][m] + x[b][m] - 1`).
- Memory-proportional migration cost (`mem_mib / mem_unit_mib`).
- Optional hysteresis locks to prevent container thrashing.
- Solver time limit and wall-clock solve-time logging on every run.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Mapping, Optional, Set, Tuple

import pulp

logger = logging.getLogger(__name__)

PairKey = Tuple[str, str]


@dataclass
class PlacementResult:
    """Structured output returned by ILP and baseline placement solvers."""

    placement: Optional[Dict[str, str]]
    status: str
    objective: Optional[float]
    solve_time_sec: float
    locks_relaxed: bool = False


def binary_vars(name: str, *keys: Iterable[Any]) -> Dict[Any, Any]:
    """Create nested dictionaries of binary PuLP variables (compatible with PuLP 2.9.0)."""
    key_list = list(keys[0])
    if len(keys) == 1:
        return {k: pulp.LpVariable(f"{name}_{k}", cat="Binary") for k in key_list}
    return {k: binary_vars(f"{name}_{k}", *keys[1:]) for k in key_list}


def container_migration_cost(
    container_spec: Mapping[str, Any],
    mem_unit_mib: float = 1024.0,
) -> float:
    """Migration cost of a single container, proportional to its memory footprint."""
    return float(container_spec["mem"]) / float(mem_unit_mib)


def compute_migration_stats(
    old_placement: Optional[Mapping[str, str]],
    new_placement: Mapping[str, str],
    containers: Mapping[str, Mapping[str, Any]],
    mem_unit_mib: float = 1024.0,
) -> Tuple[int, float]:
    """Return `(migration_count, total_migration_cost)` between two placements."""
    if not old_placement:
        return 0, 0.0

    count = 0
    cost = 0.0
    for c, new_node in new_placement.items():
        old_node = old_placement.get(c)
        if old_node is not None and old_node != new_node:
            count += 1
            cost += container_migration_cost(containers[c], mem_unit_mib=mem_unit_mib)
    return count, cost


def _extract_valid_placement(
    x: Mapping[str, Mapping[str, pulp.LpVariable]],
    containers: Mapping[str, Mapping[str, Any]],
    nodes: Mapping[str, Mapping[str, float]],
    headroom_ratio: float,
    tol: float = 1e-6,
) -> Optional[Dict[str, str]]:
    """Extract `{container: node}` from PuLP variables and verify feasibility."""
    placement: Dict[str, str] = {}
    for c in containers:
        chosen = [m for m in nodes if (pulp.value(x[c][m]) or 0.0) > 0.5]
        if len(chosen) != 1:
            return None
        placement[c] = chosen[0]

    # Verify CPU and memory headroom limits hold on every node
    load_cpu = {m: 0.0 for m in nodes}
    load_mem = {m: 0.0 for m in nodes}
    for c, m in placement.items():
        load_cpu[m] += float(containers[c]["cpu"])
        load_mem[m] += float(containers[c]["mem"])

    for m, cap in nodes.items():
        if load_cpu[m] > headroom_ratio * float(cap["cpu"]) + tol:
            return None
        if load_mem[m] > headroom_ratio * float(cap["mem"]) + tol:
            return None

    return placement


def _solve_ilp_once(
    containers: Mapping[str, Mapping[str, Any]],
    nodes: Mapping[str, Mapping[str, float]],
    interference: Mapping[PairKey, float],
    current: Optional[Mapping[str, str]],
    locked_containers: Set[str],
    headroom_ratio: float,
    w1_nodes: float,
    w2_interference: float,
    w3_migration: float,
    mem_unit_mib: float,
    time_limit_seconds: int,
) -> PlacementResult:
    """Build and solve a single PuLP CBC instance."""
    t0 = time.perf_counter()

    if not containers:
        return PlacementResult(placement={}, status="Optimal", objective=0.0, solve_time_sec=0.0)

    container_ids = list(containers.keys())
    node_ids = list(nodes.keys())

    prob = pulp.LpProblem("container_placement", pulp.LpMinimize)

    # x[c][m] = 1 iff container c is assigned to node m
    x = binary_vars("x", container_ids, node_ids)
    # used[m] = 1 iff node m hosts at least one container
    used = binary_vars("used", node_ids)

    # Linearized pairwise co-location variables only for pairs with positive penalty
    pairs = []
    same: Dict[int, Dict[str, pulp.LpVariable]] = {}
    if w2_interference > 0.0 and interference:
        pairs = [
            p
            for p, pen in interference.items()
            if pen > 0.0 and p[0] in containers and p[1] in containers and p[0] != p[1]
        ]
        if pairs:
            same = binary_vars("same", range(len(pairs)), node_ids)

    # Migration indicator variables: moved[c] = 1 iff c leaves its current node
    moved: Dict[str, pulp.LpVariable] = {}
    if current and w3_migration > 0.0:
        migratable = [c for c in container_ids if c in current and current[c] in nodes]
        if migratable:
            moved = binary_vars("moved", migratable)

    # --- Objective ---
    nodes_term = pulp.lpSum(used[m] for m in node_ids)
    interference_term = (
        pulp.lpSum(
            float(interference[p]) * same[i][m]
            for i, p in enumerate(pairs)
            for m in node_ids
        )
        if pairs
        else 0.0
    )
    migration_term = (
        pulp.lpSum(
            container_migration_cost(containers[c], mem_unit_mib=mem_unit_mib) * moved[c]
            for c in moved
        )
        if moved
        else 0.0
    )

    prob += (
        float(w1_nodes) * nodes_term
        + float(w2_interference) * interference_term
        + float(w3_migration) * migration_term
    )

    # --- Constraints ---
    # 1. Every container is placed on exactly one node
    for c in container_ids:
        prob += pulp.lpSum(x[c][m] for m in node_ids) == 1, f"assign_{c}"

    # 2. Node CPU and memory headroom capacity limits (and node-active linking)
    for m in node_ids:
        cap_cpu = headroom_ratio * float(nodes[m]["cpu"])
        cap_mem = headroom_ratio * float(nodes[m]["mem"])
        prob += (
            pulp.lpSum(float(containers[c]["cpu"]) * x[c][m] for c in container_ids)
            <= cap_cpu * used[m]
        ), f"cpu_cap_{m}"
        prob += (
            pulp.lpSum(float(containers[c]["mem"]) * x[c][m] for c in container_ids)
            <= cap_mem * used[m]
        ), f"mem_cap_{m}"

    # 3. Pairwise interference linearization: same[i][m] >= x[a][m] + x[b][m] - 1
    for i, (a, b) in enumerate(pairs):
        for m in node_ids:
            prob += same[i][m] >= x[a][m] + x[b][m] - 1, f"same_{i}_{m}"

    # 4. Migration detection: moved[c] >= 1 - x[c][current[c]]
    for c in moved:
        prob += moved[c] >= 1 - x[c][current[c]], f"moved_{c}"

    # 5. Hysteresis locks: pin recently migrated containers to their current node
    if current and locked_containers:
        for c in locked_containers:
            if c in containers and c in current and current[c] in nodes:
                prob += x[c][current[c]] == 1, f"lock_{c}"

    # Solve with CBC and a strict wall-clock time limit
    solver = pulp.PULP_CBC_CMD(msg=False, timeLimit=int(time_limit_seconds))
    prob.solve(solver)
    solve_time = time.perf_counter() - t0
    raw_status = pulp.LpStatus.get(prob.status, str(prob.status))

    placement = _extract_valid_placement(x, containers, nodes, headroom_ratio=headroom_ratio)
    if placement is not None:
        hit_time_limit = (
            getattr(prob, "sol_status", None) == pulp.LpSolutionIntegerFeasible
            or solve_time >= float(time_limit_seconds) * 0.98
        )
        if hit_time_limit:
            status = "TimeLimitFeasible"
        elif raw_status == "Optimal":
            status = "Optimal"
        else:
            status = f"Feasible ({raw_status})"
        obj_val = float(pulp.value(prob.objective))
    else:
        if solve_time >= float(time_limit_seconds) * 0.98 and raw_status != "Infeasible":
            status = "TimeLimitNoSolution"
        else:
            status = raw_status if raw_status != "Optimal" else "Infeasible"
        obj_val = None

    logger.info(
        "ILP solve finished: containers=%d nodes=%d pairs=%d status=%s solve_time=%.4fs",
        len(container_ids),
        len(node_ids),
        len(pairs),
        status,
        solve_time,
    )
    return PlacementResult(
        placement=placement,
        status=status,
        objective=obj_val,
        solve_time_sec=solve_time,
    )


def solve_placement(
    containers: Mapping[str, Mapping[str, Any]],
    nodes: Mapping[str, Mapping[str, float]],
    interference: Optional[Mapping[PairKey, float]] = None,
    current: Optional[Mapping[str, str]] = None,
    locked_containers: Optional[Iterable[str]] = None,
    headroom_ratio: float = 0.80,
    w1_nodes: float = 10.0,
    w2_interference: float = 2.0,
    w3_migration: float = 5.0,
    mem_unit_mib: float = 1024.0,
    time_limit_seconds: int = 10,
) -> PlacementResult:
    """Solve the dynamic, interference-aware, migration-aware placement ILP.

    If hysteresis locks make the problem infeasible (for example, when locked
    containers' demands grow past a node's headroom), automatically relaxes the
    locks and re-solves so capacity constraints are never violated.
    """
    inter = interference or {}
    locks = set(locked_containers) if locked_containers else set()

    result = _solve_ilp_once(
        containers=containers,
        nodes=nodes,
        interference=inter,
        current=current,
        locked_containers=locks,
        headroom_ratio=headroom_ratio,
        w1_nodes=w1_nodes,
        w2_interference=w2_interference,
        w3_migration=w3_migration,
        mem_unit_mib=mem_unit_mib,
        time_limit_seconds=time_limit_seconds,
    )

    if result.placement is None and locks:
        logger.warning(
            "ILP infeasible with %d hysteresis lock(s); relaxing locks to preserve capacity limits.",
            len(locks),
        )
        relaxed = _solve_ilp_once(
            containers=containers,
            nodes=nodes,
            interference=inter,
            current=current,
            locked_containers=set(),
            headroom_ratio=headroom_ratio,
            w1_nodes=w1_nodes,
            w2_interference=w2_interference,
            w3_migration=w3_migration,
            mem_unit_mib=mem_unit_mib,
            time_limit_seconds=time_limit_seconds,
        )
        relaxed.solve_time_sec += result.solve_time_sec
        relaxed.locks_relaxed = True
        return relaxed

    return result
