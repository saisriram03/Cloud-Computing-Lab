"""Phase 2: Multi-seed, multi-scale simulated experiments + raw ILP scalability benchmark.

Runs all five placement methods (first_fit, best_fit, ilp_no_interference,
ilp_no_migration, ilp_full) over >=20 seeds and scales 10, 25, 50 containers,
aggregates mean & standard deviation, and saves reproducible CSVs + metadata.

Example:
    python -m experiments.run_sim --scales 10 25 50 --seeds 20 --steps 100
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import os
import platform
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

import numpy as np
import pulp

from src.baselines import ALL_METHODS
from src.config import build_nodes, load_config
from src.interference import InterferenceEstimator
from src.metrics import save_metrics_csv, summarize_run
from src.model import solve_placement
from src.simulator import run_simulation
from src.workload import generate_workload

RUN_FIELDS = (
    "scale",
    "num_nodes",
    "seed",
    "method",
    "mean_nodes_used",
    "mean_interference",
    "total_migrations",
    "total_migration_cost",
    "total_overloaded_node_steps",
    "total_over_headroom_node_steps",
    "reoptimizations",
    "mean_solve_time_sec",
    "max_solve_time_sec",
    "timeout_rate",
    "fallback_rate",
)

SUMMARY_METRICS = (
    "mean_nodes_used",
    "mean_interference",
    "total_migrations",
    "total_migration_cost",
    "total_overloaded_node_steps",
    "total_over_headroom_node_steps",
    "reoptimizations",
    "mean_solve_time_sec",
    "max_solve_time_sec",
    "timeout_rate",
    "fallback_rate",
)

SCALABILITY_FIELDS = (
    "scale",
    "num_nodes",
    "seed",
    "solve_type",
    "nonzero_pairs",
    "solve_time_sec",
    "status",
    "hit_time_limit",
    "feasible",
)


def _run_one_job(job: Tuple[int, int, str, int, Dict[str, Any], str | None]) -> Dict[str, Any]:
    """Worker function for one `(scale, seed, method)` simulation run."""
    scale, seed, method, num_steps, cfg, trace_csv_path = job
    nodes = build_nodes(cfg, num_containers=scale)
    trace = generate_workload(scale, num_steps, cfg, seed=seed)

    records, _ = run_simulation(
        method=method,
        config=cfg,
        num_containers=scale,
        num_steps=num_steps,
        seed=seed,
        nodes=nodes,
        workload_trace=trace,
        csv_path=trace_csv_path,
    )
    summary = summarize_run(records)
    reopt_records = [r for r in records if r.reoptimized]
    n_reopt = max(1, len(reopt_records))
    timeout_rate = sum(1 for r in reopt_records if "TimeLimit" in r.status) / n_reopt
    fallback_rate = sum(1 for r in reopt_records if r.status == "GreedyFallback") / n_reopt

    return {
        "scale": scale,
        "num_nodes": len(nodes),
        "seed": seed,
        "method": method,
        "mean_nodes_used": round(summary["mean_nodes_used"], 6),
        "mean_interference": round(summary["mean_interference"], 6),
        "total_migrations": round(summary["total_migrations"], 6),
        "total_migration_cost": round(summary["total_migration_cost"], 6),
        "total_overloaded_node_steps": round(summary["total_overloaded_node_steps"], 6),
        "total_over_headroom_node_steps": round(summary["total_over_headroom_node_steps"], 6),
        "reoptimizations": round(summary["reoptimizations"], 6),
        "mean_solve_time_sec": round(summary["mean_solve_time_sec"], 6),
        "max_solve_time_sec": round(summary["max_solve_time_sec"], 6),
        "timeout_rate": round(timeout_rate, 6),
        "fallback_rate": round(fallback_rate, 6),
    }


def _benchmark_raw_ilp_job(job: Tuple[int, int, int, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Measure raw ILP solve time (no fallback) for cold init and warm re-opt."""
    scale, seed, time_limit, cfg = job
    nodes = build_nodes(cfg, num_containers=scale)
    trace = generate_workload(scale, 5, cfg, seed=seed)
    est = InterferenceEstimator(cfg)

    headroom = float(cfg["cluster"]["headroom_ratio"])
    weights = cfg["ilp"]["weights"]
    mem_unit = float(cfg["ilp"].get("migration_mem_unit_mib", 1024.0))

    inter0 = est.estimate(trace[0], nodes)
    pairs0 = sum(1 for v in inter0.values() if v > 0.0)
    r0 = solve_placement(
        containers=trace[0],
        nodes=nodes,
        interference=inter0,
        headroom_ratio=headroom,
        w1_nodes=float(weights["w1_nodes"]),
        w2_interference=float(weights["w2_interference"]),
        w3_migration=float(weights["w3_migration"]),
        mem_unit_mib=mem_unit,
        time_limit_seconds=time_limit,
    )

    rows = [
        {
            "scale": scale,
            "num_nodes": len(nodes),
            "seed": seed,
            "solve_type": "init",
            "nonzero_pairs": pairs0,
            "solve_time_sec": round(r0.solve_time_sec, 6),
            "status": r0.status,
            "hit_time_limit": int("TimeLimit" in r0.status),
            "feasible": int(r0.placement is not None),
        }
    ]

    # Warm re-optimization after 4 steps of workload drift
    inter4 = est.estimate(trace[4], nodes)
    pairs4 = sum(1 for v in inter4.values() if v > 0.0)
    r4 = solve_placement(
        containers=trace[4],
        nodes=nodes,
        interference=inter4,
        current=r0.placement,
        headroom_ratio=headroom,
        w1_nodes=float(weights["w1_nodes"]),
        w2_interference=float(weights["w2_interference"]),
        w3_migration=float(weights["w3_migration"]),
        mem_unit_mib=mem_unit,
        time_limit_seconds=time_limit,
    )
    rows.append(
        {
            "scale": scale,
            "num_nodes": len(nodes),
            "seed": seed,
            "solve_type": "reopt",
            "nonzero_pairs": pairs4,
            "solve_time_sec": round(r4.solve_time_sec, 6),
            "status": r4.status,
            "hit_time_limit": int("TimeLimit" in r4.status),
            "feasible": int(r4.placement is not None),
        }
    )
    return rows


def aggregate_runs(run_rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Compute mean and sample standard deviation per `(scale, method)`."""
    grouped: Dict[Tuple[int, str], List[Mapping[str, Any]]] = {}
    for row in run_rows:
        key = (int(row["scale"]), str(row["method"]))
        grouped.setdefault(key, []).append(row)

    summary_rows: List[Dict[str, Any]] = []
    method_order = {m: i for i, m in enumerate(ALL_METHODS)}
    for (scale, method), rows in sorted(
        grouped.items(), key=lambda kv: (kv[0][0], method_order.get(kv[0][1], 99))
    ):
        out: Dict[str, Any] = {
            "scale": scale,
            "num_nodes": int(rows[0]["num_nodes"]),
            "method": method,
            "num_seeds": len(rows),
        }
        for col in SUMMARY_METRICS:
            vals = np.array([float(r[col]) for r in rows], dtype=float)
            ddof = 1 if len(vals) > 1 else 0
            out[f"{col}_mean"] = round(float(np.mean(vals)), 6)
            out[f"{col}_std"] = round(float(np.std(vals, ddof=ddof)), 6)
        summary_rows.append(out)

    return summary_rows


def _write_csv(rows: Sequence[Mapping[str, Any]], fields: Sequence[str], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def run_experiments(
    scales: Sequence[int] = (10, 25, 50),
    num_seeds: int = 20,
    seed_start: int = 0,
    num_steps: int = 100,
    time_limit_seconds: int = 2,
    max_ilp_containers: int = 25,
    workers: int | None = None,
    out_dir: str | Path = "results/sim",
    config_path: str | Path | None = None,
    run_scalability_probe: bool = True,
    scalability_scales: Sequence[int] = (10, 15, 20, 25, 35, 50),
    scalability_seeds: int = 5,
    scalability_time_limit: int = 10,
) -> Dict[str, Any]:
    """Execute the full multi-seed simulated experiment suite and save all outputs."""
    t_start = time.perf_counter()
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    cfg = copy.deepcopy(load_config(config_path))
    cfg["ilp"]["time_limit_seconds"] = int(time_limit_seconds)
    cfg["ilp"]["greedy_fallback"]["enabled"] = True
    cfg["ilp"]["greedy_fallback"]["max_ilp_containers"] = int(max_ilp_containers)
    cfg["ilp"]["greedy_fallback"]["fallback_on_timeout"] = True

    seeds = list(range(seed_start, seed_start + num_seeds))
    n_workers = workers if workers is not None else min(12, os.cpu_count() or 1)
    n_workers = max(1, int(n_workers))

    jobs: List[Tuple[int, int, str, int, Dict[str, Any], str | None]] = []
    for scale in scales:
        for seed in seeds:
            for method in ALL_METHODS:
                trace_csv: str | None = None
                if seed == seeds[0] and scale == scales[0]:
                    trace_csv = str(out_path / f"trace_scale{scale}_seed{seed}_{method}.csv")
                jobs.append((int(scale), int(seed), method, int(num_steps), cfg, trace_csv))

    run_rows: List[Dict[str, Any]] = []
    if n_workers == 1:
        for job in jobs:
            run_rows.append(_run_one_job(job))
    else:
        with ProcessPoolExecutor(max_workers=n_workers) as pool:
            futures = [pool.submit(_run_one_job, job) for job in jobs]
            for fut in as_completed(futures):
                run_rows.append(fut.result())

    method_order = {m: i for i, m in enumerate(ALL_METHODS)}
    run_rows.sort(key=lambda r: (int(r["scale"]), int(r["seed"]), method_order[r["method"]]))

    summary_rows = aggregate_runs(run_rows)
    summary_fields = ["scale", "num_nodes", "method", "num_seeds"]
    for col in SUMMARY_METRICS:
        summary_fields.extend([f"{col}_mean", f"{col}_std"])

    _write_csv(run_rows, RUN_FIELDS, out_path / "sim_runs.csv")
    _write_csv(summary_rows, summary_fields, out_path / "sim_summary.csv")

    scalability_rows: List[Dict[str, Any]] = []
    if run_scalability_probe:
        probe_jobs = [
            (int(sc), int(s), int(scalability_time_limit), cfg)
            for sc in scalability_scales
            for s in range(seed_start, seed_start + scalability_seeds)
        ]
        if n_workers == 1:
            for pjob in probe_jobs:
                scalability_rows.extend(_benchmark_raw_ilp_job(pjob))
        else:
            with ProcessPoolExecutor(max_workers=n_workers) as pool:
                futures = [pool.submit(_benchmark_raw_ilp_job, pjob) for pjob in probe_jobs]
                for fut in as_completed(futures):
                    scalability_rows.extend(fut.result())

        scalability_rows.sort(key=lambda r: (int(r["scale"]), r["solve_type"], int(r["seed"])))
        _write_csv(scalability_rows, SCALABILITY_FIELDS, out_path / "ilp_scalability.csv")

    elapsed = time.perf_counter() - t_start
    metadata = {
        "scales": list(scales),
        "seeds": seeds,
        "num_steps": num_steps,
        "time_limit_seconds": time_limit_seconds,
        "max_ilp_containers": max_ilp_containers,
        "interference_source": cfg["interference"]["source"],
        "weights": cfg["ilp"]["weights"],
        "headroom_ratio": cfg["cluster"]["headroom_ratio"],
        "change_threshold": cfg["simulation"]["change_threshold"],
        "hysteresis_steps": cfg["simulation"]["hysteresis_steps"],
        "scalability_probe": {
            "enabled": run_scalability_probe,
            "scales": list(scalability_scales),
            "num_seeds": scalability_seeds,
            "time_limit_seconds": scalability_time_limit,
        },
        "environment": {
            "python": platform.python_version(),
            "pulp": pulp.__version__,
            "cpu_count": os.cpu_count(),
            "workers_used": n_workers,
        },
        "total_wall_time_sec": round(elapsed, 2),
    }
    with (out_path / "run_metadata.json").open("w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2)

    return {
        "runs": run_rows,
        "summary": summary_rows,
        "scalability": scalability_rows,
        "metadata": metadata,
    }


def print_summary_table(summary_rows: Sequence[Mapping[str, Any]]) -> None:
    """Print a readable mean ± std summary table to stdout."""
    print(
        f"{'Scale':>5} {'Method':<20} {'Nodes':>12} {'Interf':>14} "
        f"{'Migs':>14} {'MigCost':>14} {'Overld':>7} {'SolveT(s)':>14} {'TO%':>5} {'FB%':>5}"
    )
    print("-" * 120)
    for r in summary_rows:
        print(
            f"{int(r['scale']):>5d} {r['method']:<20} "
            f"{r['mean_nodes_used_mean']:>5.2f}±{r['mean_nodes_used_std']:<5.2f} "
            f"{r['mean_interference_mean']:>6.2f}±{r['mean_interference_std']:<6.2f} "
            f"{r['total_migrations_mean']:>6.1f}±{r['total_migrations_std']:<6.1f} "
            f"{r['total_migration_cost_mean']:>6.2f}±{r['total_migration_cost_std']:<6.2f} "
            f"{r['total_overloaded_node_steps_mean']:>7.1f} "
            f"{r['mean_solve_time_sec_mean']:>6.3f}±{r['mean_solve_time_sec_std']:<6.3f} "
            f"{100.0 * r['timeout_rate_mean']:>4.0f}% "
            f"{100.0 * r['fallback_rate_mean']:>4.0f}%"
        )


def print_scalability_report(scalability_rows: Sequence[Mapping[str, Any]]) -> None:
    """Print raw ILP scalability (no fallback) summary per scale and solve type."""
    if not scalability_rows:
        return
    print("\nRaw ILP Scalability Probe (no fallback):")
    print(f"{'Scale':>5} {'Nodes':>5} {'Type':<6} {'Pairs':>6} {'SolveT(s) mean±std':>20} {'TimeLimit%':>11}")
    print("-" * 62)
    grouped: Dict[Tuple[int, str], List[Mapping[str, Any]]] = {}
    for row in scalability_rows:
        grouped.setdefault((int(row["scale"]), str(row["solve_type"])), []).append(row)

    for (scale, stype), rows in sorted(grouped.items()):
        times = np.array([float(r["solve_time_sec"]) for r in rows], dtype=float)
        pairs = float(np.mean([float(r["nonzero_pairs"]) for r in rows]))
        tl_pct = 100.0 * float(np.mean([float(r["hit_time_limit"]) for r in rows]))
        ddof = 1 if len(times) > 1 else 0
        print(
            f"{scale:>5d} {int(rows[0]['num_nodes']):>5d} {stype:<6} {pairs:>6.0f} "
            f"{np.mean(times):>9.3f} ± {np.std(times, ddof=ddof):<8.3f} {tl_pct:>10.0f}%"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Phase 2 simulated placement experiments.")
    parser.add_argument("--scales", type=int, nargs="+", default=[10, 25, 50])
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--seed-start", type=int, default=0)
    parser.add_argument("--steps", type=int, default=100)
    parser.add_argument("--time-limit", type=int, default=2)
    parser.add_argument("--max-ilp-containers", type=int, default=25)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--out-dir", type=str, default="results/sim")
    parser.add_argument("--config", type=str, default=None)
    parser.add_argument("--skip-scalability", action="store_true")
    parser.add_argument("--scalability-time-limit", type=int, default=10)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    out = run_experiments(
        scales=args.scales,
        num_seeds=args.seeds,
        seed_start=args.seed_start,
        num_steps=args.steps,
        time_limit_seconds=args.time_limit,
        max_ilp_containers=args.max_ilp_containers,
        workers=args.workers,
        out_dir=args.out_dir,
        config_path=args.config,
        run_scalability_probe=not args.skip_scalability,
        scalability_time_limit=args.scalability_time_limit,
    )
    print(f"\nCompleted in {out['metadata']['total_wall_time_sec']:.2f}s "
          f"(seeds={args.seed_start}..{args.seed_start + args.seeds - 1}, steps={args.steps})")
    print_summary_table(out["summary"])
    print_scalability_report(out["scalability"])


if __name__ == "__main__":
    main()
