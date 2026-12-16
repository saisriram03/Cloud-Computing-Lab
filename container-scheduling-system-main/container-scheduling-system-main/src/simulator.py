"""Pure-Python dynamic container placement simulator.

Runs a multi-step time loop over a drifting workload trace:
- Re-runs the placement algorithm ONLY when any container's CPU or memory demand
  changes by more than `change_threshold` relative to its demand at the last
  optimization step.
- Enforces per-container hysteresis (`hysteresis_steps` minimum steps between
  migrations of the same container) for migration-aware placers to avoid thrashing.
- Records full per-step metrics compatible with CSV export and plotting.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from src.baselines import ALL_METHODS, Placer, make_placer
from src.config import build_nodes, load_config
from src.interference import InterferenceEstimator
from src.metrics import StepMetric, evaluate_step, save_metrics_csv, summarize_run
from src.workload import generate_workload


def demand_exceeds_threshold(
    current_demands: Mapping[str, Mapping[str, Any]],
    reference_demands: Mapping[str, Mapping[str, Any]],
    threshold: float,
) -> bool:
    """Return True iff any container's CPU or memory changed by more than `threshold`."""
    if set(current_demands.keys()) != set(reference_demands.keys()):
        return True

    for cid, curr in current_demands.items():
        ref = reference_demands[cid]
        cpu_rel = abs(float(curr["cpu"]) - float(ref["cpu"])) / max(float(ref["cpu"]), 1e-9)
        mem_rel = abs(float(curr["mem"]) - float(ref["mem"])) / max(float(ref["mem"]), 1e-9)
        if cpu_rel > threshold or mem_rel > threshold:
            return True

    return False


def run_simulation(
    method: str | Placer = "ilp_full",
    config: Optional[Mapping[str, Any]] = None,
    num_containers: Optional[int] = None,
    num_steps: Optional[int] = None,
    seed: Optional[int] = None,
    num_nodes: Optional[int] = None,
    node_cpu: Optional[float] = None,
    node_mem_mib: Optional[float] = None,
    nodes: Optional[Mapping[str, Mapping[str, float]]] = None,
    workload_trace: Optional[Sequence[Mapping[str, Mapping[str, Any]]]] = None,
    csv_path: Optional[str | Path] = None,
) -> Tuple[List[StepMetric], Dict[str, str]]:
    """Run one complete simulation and return `(step_metrics, final_placement)`."""
    cfg = config if config is not None else load_config()
    sim_cfg = cfg["simulation"]
    headroom_ratio = float(cfg["cluster"]["headroom_ratio"])
    mem_unit_mib = float(cfg["ilp"].get("migration_mem_unit_mib", 1024.0))

    n_containers = int(
        num_containers if num_containers is not None else sim_cfg["num_containers"]
    )
    n_steps = int(num_steps if num_steps is not None else sim_cfg["num_steps"])
    run_seed = int(seed if seed is not None else sim_cfg["seed"])
    change_threshold = float(sim_cfg["change_threshold"])
    hysteresis_steps = int(sim_cfg["hysteresis_steps"])

    # Build cluster nodes (either supplied explicitly, overridden, or scaled by config)
    cluster_nodes = (
        {m: dict(spec) for m, spec in nodes.items()}
        if nodes is not None
        else build_nodes(
            cfg,
            num_containers=n_containers,
            num_nodes=num_nodes,
            node_cpu=node_cpu,
            node_mem_mib=node_mem_mib,
        )
    )

    # Generate or reuse the workload trace
    trace = (
        list(workload_trace)
        if workload_trace is not None
        else generate_workload(n_containers, n_steps, cfg, seed=run_seed)
    )

    placer = make_placer(method, cfg) if isinstance(method, str) else method
    estimator = InterferenceEstimator(cfg)

    metrics: List[StepMetric] = []
    current_placement: Optional[Dict[str, str]] = None
    last_opt_demands: Optional[Dict[str, Dict[str, Any]]] = None
    last_migrated_step: Dict[str, int] = {}

    for step, containers in enumerate(trace):
        pairwise = estimator.estimate(containers, cluster_nodes)

        if step == 0:
            triggered = True
        else:
            assert last_opt_demands is not None
            triggered = demand_exceeds_threshold(containers, last_opt_demands, change_threshold)

        old_placement = dict(current_placement) if current_placement is not None else None

        if triggered:
            # Containers migrated fewer than `hysteresis_steps` ago are locked on their node
            locked: Set[str] = set()
            if current_placement is not None and placer.uses_hysteresis and hysteresis_steps > 0:
                locked = {
                    cid
                    for cid, prev_step in last_migrated_step.items()
                    if (step - prev_step) < hysteresis_steps
                }

            result = placer.place(
                containers=containers,
                nodes=cluster_nodes,
                interference=pairwise,
                current=current_placement,
                locked_containers=locked,
            )
            solve_time = result.solve_time_sec
            status = result.status

            if result.placement is not None:
                new_placement = result.placement
                # Record step of migration for every container that actually moved
                if current_placement is not None:
                    for cid, new_node in new_placement.items():
                        if current_placement.get(cid) != new_node:
                            last_migrated_step[cid] = step
                current_placement = new_placement
                last_opt_demands = copy.deepcopy(dict(containers))
            else:
                # Solver could not find a feasible placement: keep current placement if any
                if current_placement is None:
                    raise RuntimeError(
                        f"Initial placement failed at step 0 for method={placer.name!r} "
                        f"(status={status}). Check cluster capacity and scale config."
                    )
        else:
            solve_time = 0.0
            status = "Skipped"

        assert current_placement is not None
        step_metric = evaluate_step(
            step=step,
            method=placer.name,
            seed=run_seed,
            placement=current_placement,
            old_placement=old_placement,
            containers=containers,
            nodes=cluster_nodes,
            pairwise_interference=pairwise,
            headroom_ratio=headroom_ratio,
            mem_unit_mib=mem_unit_mib,
            reoptimized=triggered,
            solve_time_sec=solve_time,
            status=status,
        )
        metrics.append(step_metric)

    if csv_path is not None:
        save_metrics_csv(metrics, csv_path)

    assert current_placement is not None
    return metrics, current_placement


def main() -> None:
    """Quick CLI smoke test comparing all methods on the default config."""
    cfg = load_config()
    n_containers = cfg["simulation"]["num_containers"]
    n_steps = cfg["simulation"]["num_steps"]
    seed = cfg["simulation"]["seed"]
    nodes = build_nodes(cfg, num_containers=n_containers)
    trace = generate_workload(n_containers, n_steps, cfg, seed=seed)

    print(
        f"Simulation smoke run: containers={n_containers}, nodes={len(nodes)}, "
        f"steps={n_steps}, seed={seed}, interference={cfg['interference']['source']}"
    )
    print(
        f"{'Method':<22} {'Nodes':>6} {'Interf':>8} {'Migs':>6} "
        f"{'MigCost':>8} {'Overld':>7} {'Reopt':>6} {'MeanT(s)':>9}"
    )
    print("-" * 80)

    for method in ALL_METHODS:
        records, _ = run_simulation(
            method=method,
            config=cfg,
            num_containers=n_containers,
            num_steps=n_steps,
            seed=seed,
            nodes=nodes,
            workload_trace=trace,
        )
        s = summarize_run(records)
        print(
            f"{method:<22} {s['mean_nodes_used']:>6.2f} {s['mean_interference']:>8.3f} "
            f"{int(s['total_migrations']):>6d} {s['total_migration_cost']:>8.2f} "
            f"{int(s['total_overloaded_node_steps']):>7d} {int(s['reoptimizations']):>6d} "
            f"{s['mean_solve_time_sec']:>9.4f}"
        )


if __name__ == "__main__":
    main()
