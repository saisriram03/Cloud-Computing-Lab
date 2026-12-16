"""Sensitivity sweep over the migration weight `w3_migration` (exact ILP, 20 seeds).

Demonstrates the continuous trade-off between modelled pairwise interference and
memory-proportional migration cost as `w3` varies across [0.0, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0].

Example:
    python -m experiments.sweep_weights --scale 10 --seeds 20 --steps 100
"""

from __future__ import annotations

import argparse
import copy
import csv
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from src.config import build_nodes, load_config
from src.metrics import summarize_run
from src.simulator import run_simulation
from src.workload import generate_workload

DEFAULT_W3_VALUES = (0.0, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0)


def _run_sweep_job(job: Tuple[float, int, int, int, Dict[str, Any]]) -> Dict[str, Any]:
    w3, seed, scale, num_steps, base_cfg = job
    cfg = copy.deepcopy(base_cfg)
    cfg["ilp"]["weights"]["w3_migration"] = float(w3)
    # Use ilp_no_migration semantics when w3 == 0.0 so the left endpoint matches the ablation
    method = "ilp_no_migration" if w3 == 0.0 else "ilp_full"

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
    )
    s = summarize_run(records)
    return {
        "w3_migration": float(w3),
        "seed": int(seed),
        "scale": int(scale),
        "mean_nodes_used": round(s["mean_nodes_used"], 6),
        "mean_interference": round(s["mean_interference"], 6),
        "total_migrations": round(s["total_migrations"], 6),
        "total_migration_cost": round(s["total_migration_cost"], 6),
        "total_overloaded_node_steps": round(s["total_overloaded_node_steps"], 6),
        "mean_solve_time_sec": round(s["mean_solve_time_sec"], 6),
    }


def plot_w3_sweep(summary_rows: Sequence[Mapping[str, Any]], out_path: Path) -> Path:
    """Plot (left) interference & migration cost vs w3 and (right) Pareto trade-off curve."""
    w3_vals = [float(r["w3_migration"]) for r in summary_rows]
    interf_mean = [float(r["mean_interference_mean"]) for r in summary_rows]
    interf_std = [float(r["mean_interference_std"]) for r in summary_rows]
    mig_mean = [float(r["total_migration_cost_mean"]) for r in summary_rows]
    mig_std = [float(r["total_migration_cost_std"]) for r in summary_rows]

    fig, axes = plt.subplots(1, 2, figsize=(12.5, 4.8))

    # Left: dual-axis curve vs w3 index (categorical spacing so 0..20 is legible)
    x = np.arange(len(w3_vals))
    ax1 = axes[0]
    c1, c2 = "#1f77b4", "#d62728"
    l1 = ax1.errorbar(
        x, interf_mean, yerr=interf_std, marker="o", color=c1, linewidth=2, capsize=4,
        label="Modelled interference (mean ± std)",
    )
    ax1.set_xticks(x)
    ax1.set_xticklabels([f"{w:g}" for w in w3_vals])
    ax1.set_xlabel("Migration weight (w3)")
    ax1.set_ylabel("Mean modelled interference", color=c1)
    ax1.tick_params(axis="y", labelcolor=c1)
    ax1.set_title("Effect of Migration Weight (w3) on Trade-off")
    ax1.grid(True, linestyle="--", alpha=0.4)

    ax2 = ax1.twinx()
    lower_mig = [min(m, s) for m, s in zip(mig_mean, mig_std)]
    l2 = ax2.errorbar(
        x, mig_mean, yerr=[lower_mig, mig_std], marker="s", color=c2, linewidth=2, capsize=4,
        linestyle="--", label="Migration cost GiB (mean ± std)",
    )
    ax2.set_ylabel("Total migration cost (GiB)", color=c2)
    ax2.tick_params(axis="y", labelcolor=c2)
    ax1.legend([l1, l2], ["Modelled interference", "Migration cost (GiB)"], loc="center right", fontsize=8)

    # Right: Pareto trade-off curve (Migration Cost vs Modelled Interference)
    axp = axes[1]
    axp.plot(mig_mean, interf_mean, "-o", color="#2c3e50", linewidth=2, markersize=6)
    for w, mx, iy in zip(w3_vals, mig_mean, interf_mean):
        dx = 6 if w > 0 else -28
        dy = 5 if w in (0.5, 2.0, 10.0) else -12
        axp.annotate(f"w3={w:g}", (mx, iy), textcoords="offset points", xytext=(dx, dy), fontsize=8)
    axp.set_xlabel("Total migration cost (GiB moved, log scale)")
    axp.set_ylabel("Mean modelled interference per step")
    axp.set_title("Pareto Trade-off Curve (Scale=10, 20 Seeds)")
    axp.set_xscale("symlog", linthresh=1.0)
    axp.grid(True, linestyle="--", alpha=0.4)

    fig.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=200)
    plt.close(fig)
    return out_path


def run_w3_sweep(
    w3_values: Sequence[float] = DEFAULT_W3_VALUES,
    scale: int = 10,
    num_seeds: int = 20,
    seed_start: int = 0,
    num_steps: int = 100,
    time_limit_seconds: int = 2,
    workers: int | None = None,
    out_dir: str | Path = "results/sim",
    plot_out: str | Path = "results/plots/w3_tradeoff_sweep.png",
) -> List[Dict[str, Any]]:
    """Run the migration-weight sensitivity sweep and save CSVs + plot."""
    t0 = time.perf_counter()
    cfg = copy.deepcopy(load_config())
    cfg["ilp"]["time_limit_seconds"] = int(time_limit_seconds)

    seeds = list(range(seed_start, seed_start + num_seeds))
    jobs = [(float(w3), s, int(scale), int(num_steps), cfg) for w3 in w3_values for s in seeds]
    n_workers = max(1, int(workers if workers is not None else min(12, os.cpu_count() or 1)))

    rows: List[Dict[str, Any]] = []
    if n_workers == 1:
        for job in jobs:
            rows.append(_run_sweep_job(job))
    else:
        with ProcessPoolExecutor(max_workers=n_workers) as pool:
            futures = [pool.submit(_run_sweep_job, j) for j in jobs]
            for fut in as_completed(futures):
                rows.append(fut.result())

    rows.sort(key=lambda r: (float(r["w3_migration"]), int(r["seed"])))

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    with (out_path / "w3_sweep_runs.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    metric_cols = (
        "mean_nodes_used",
        "mean_interference",
        "total_migrations",
        "total_migration_cost",
        "mean_solve_time_sec",
    )
    summary_rows: List[Dict[str, Any]] = []
    for w3 in sorted({float(w) for w in w3_values}):
        sub = [r for r in rows if float(r["w3_migration"]) == w3]
        item: Dict[str, Any] = {"w3_migration": w3, "scale": scale, "num_seeds": len(sub)}
        for col in metric_cols:
            vals = np.array([float(r[col]) for r in sub], dtype=float)
            ddof = 1 if len(vals) > 1 else 0
            item[f"{col}_mean"] = round(float(np.mean(vals)), 6)
            item[f"{col}_std"] = round(float(np.std(vals, ddof=ddof)), 6)
        summary_rows.append(item)

    with (out_path / "w3_sweep_summary.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(summary_rows[0].keys()))
        writer.writeheader()
        writer.writerows(summary_rows)

    plot_w3_sweep(summary_rows, Path(plot_out))

    elapsed = time.perf_counter() - t0
    print(f"\nMigration-weight sweep completed in {elapsed:.1f}s (scale={scale}, seeds={seeds[0]}..{seeds[-1]}, steps={num_steps})")
    print(f"{'w3':>6} {'Nodes':>12} {'Mod.Interf':>14} {'Migs':>14} {'MigCost(GiB)':>16} {'SolveT(s)':>13}")
    print("-" * 80)
    for r in summary_rows:
        print(
            f"{r['w3_migration']:>6.1f} "
            f"{r['mean_nodes_used_mean']:>5.2f}±{r['mean_nodes_used_std']:<5.2f} "
            f"{r['mean_interference_mean']:>6.2f}±{r['mean_interference_std']:<6.2f} "
            f"{r['total_migrations_mean']:>6.1f}±{r['total_migrations_std']:<6.1f} "
            f"{r['total_migration_cost_mean']:>7.2f}±{r['total_migration_cost_std']:<7.2f} "
            f"{r['mean_solve_time_sec_mean']:>6.3f}±{r['mean_solve_time_sec_std']:<5.3f}"
        )
    return summary_rows


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sweep w3_migration weight across 20 seeds.")
    parser.add_argument("--w3", type=float, nargs="+", default=list(DEFAULT_W3_VALUES))
    parser.add_argument("--scale", type=int, default=10)
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--steps", type=int, default=100)
    parser.add_argument("--time-limit", type=int, default=2)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--out-dir", type=str, default="results/sim")
    parser.add_argument("--plot-out", type=str, default="results/plots/w3_tradeoff_sweep.png")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    run_w3_sweep(
        w3_values=args.w3,
        scale=args.scale,
        num_seeds=args.seeds,
        num_steps=args.steps,
        time_limit_seconds=args.time_limit,
        workers=args.workers,
        out_dir=args.out_dir,
        plot_out=args.plot_out,
    )


if __name__ == "__main__":
    main()
