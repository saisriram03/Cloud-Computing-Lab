"""Generate matplotlib plots from simulation (Phase 2) and real-cluster (Phase 4) CSVs.

Produces:
- interference_vs_scale.png
- migrations_vs_scale.png (count + memory-proportional cost)
- nodes_used_vs_scale.png
- solve_time_vs_scale.png (experiment solve time + raw ILP scalability curve)
- summary_dashboard.png (2x2 overview)
- step_traces.png (optional: single-run time series shared by sim & Phase 4 k8s runs)

Example:
    python -m experiments.plot_results --sim-dir results/sim --out-dir results/plots
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path
from typing import Dict, List, Mapping, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from src.baselines import ALL_METHODS

METHOD_LABELS: Dict[str, str] = {
    "first_fit": "First Fit (incr.)",
    "best_fit": "Best Fit (incr.)",
    "ilp_no_interference": "ILP (no interf.)",
    "ilp_no_migration": "ILP (no mig.)",
    "ilp_full": "ILP (full)",
}

METHOD_COLORS: Dict[str, str] = {
    "first_fit": "#6c757d",
    "best_fit": "#adb5bd",
    "ilp_no_interference": "#e67e22",
    "ilp_no_migration": "#e74c3c",
    "ilp_full": "#1f77b4",
}


def _read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open("r", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _grouped_bar_panel(
    ax: plt.Axes,
    summary_rows: Sequence[Mapping[str, str]],
    metric_col: str,
    ylabel: str,
    title: str,
    log_y: bool = False,
) -> None:
    scales = sorted({int(r["scale"]) for r in summary_rows})
    methods = [m for m in ALL_METHODS if any(r["method"] == m for r in summary_rows)]
    lookup = {(int(r["scale"]), r["method"]): r for r in summary_rows}

    x = np.arange(len(scales), dtype=float)
    width = 0.78 / max(1, len(methods))

    for idx, method in enumerate(methods):
        means = []
        stds = []
        for sc in scales:
            row = lookup.get((sc, method))
            val = float(row[f"{metric_col}_mean"]) if row else 0.0
            sd = float(row[f"{metric_col}_std"]) if row else 0.0
            if log_y:
                val = max(val, 1e-5)
            means.append(val)
            stds.append(sd)

        offset = (idx - (len(methods) - 1) / 2.0) * width
        yerr = None if log_y else stds
        ax.bar(
            x + offset,
            means,
            width=width * 0.92,
            yerr=yerr,
            capsize=3,
            label=METHOD_LABELS.get(method, method),
            color=METHOD_COLORS.get(method, None),
            edgecolor="black",
            linewidth=0.5,
        )

    ax.set_xticks(x)
    ax.set_xticklabels([f"{sc} pods\n(fallback)" if sc > 25 else f"{sc} pods" for sc in scales])
    ax.set_ylabel(ylabel)
    ax.set_title(title)
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    if log_y:
        ax.set_yscale("log")


def _plot_scalability_panel(ax: plt.Axes, scal_rows: Sequence[Mapping[str, str]]) -> None:
    scales = sorted({int(r["scale"]) for r in scal_rows})
    for solve_type, color, marker, label, y_offset in (
        ("init", "#d62728", "o", "Cold start (init, no current)", 8),
        ("reopt", "#1f77b4", "s", "Warm re-opt (with migration cost)", -14),
    ):
        means, stds, tl_pcts = [], [], []
        for sc in scales:
            subset = [
                r for r in scal_rows if int(r["scale"]) == sc and r["solve_type"] == solve_type
            ]
            times = np.array([float(r["solve_time_sec"]) for r in subset], dtype=float)
            means.append(float(np.mean(times)) if len(times) else 0.0)
            stds.append(float(np.std(times, ddof=1)) if len(times) > 1 else 0.0)
            tl_pcts.append(100.0 * float(np.mean([float(r["hit_time_limit"]) for r in subset])) if subset else 0.0)

        # Clamp lower error bar at 0 since solve time cannot be negative
        lower_err = [min(m, s) for m, s in zip(means, stds)]
        ax.errorbar(
            scales,
            means,
            yerr=[lower_err, stds],
            marker=marker,
            linewidth=2,
            capsize=4,
            color=color,
            label=label,
        )
        for sc, y, pct in zip(scales, means, tl_pcts):
            if pct > 0:
                ax.annotate(
                    f"{pct:.0f}% TL",
                    (sc, y),
                    textcoords="offset points",
                    xytext=(0, y_offset),
                    ha="center",
                    fontsize=8,
                    color=color,
                )

    ax.set_xlabel("Number of containers")
    ax.set_ylabel("Raw ILP solve time (s)")
    ax.set_title("Raw ILP Scalability (no fallback)")
    ax.grid(True, linestyle="--", alpha=0.4)
    ax.legend(fontsize=8)


def plot_step_traces(
    trace_files: Mapping[str, Path],
    out_path: Path,
    title: str = "Per-Step Trajectory Comparison",
) -> Path:
    """Plot per-step metrics from StepMetric CSV files (works for sim & real k8s)."""
    fig, axes = plt.subplots(3, 1, figsize=(10, 9), sharex=True)
    for method, csv_path in trace_files.items():
        rows = _read_csv(csv_path)
        steps = [int(r["step"]) for r in rows]
        interf = [float(r["total_interference"]) for r in rows]
        nodes = [int(r["nodes_used"]) for r in rows]
        cum_migs = np.cumsum([int(r["migration_count"]) for r in rows])

        label = METHOD_LABELS.get(method, method)
        color = METHOD_COLORS.get(method, None)
        axes[0].plot(steps, interf, label=label, color=color, linewidth=1.6)
        axes[1].plot(steps, cum_migs, label=label, color=color, linewidth=1.6)
        axes[2].plot(steps, nodes, label=label, color=color, linewidth=1.6)

    axes[0].set_ylabel("Modelled Interference")
    axes[0].set_title(title)
    axes[0].grid(True, linestyle="--", alpha=0.4)
    axes[0].legend(ncol=3, fontsize=8)

    axes[1].set_ylabel("Cumulative Migrations")
    axes[1].grid(True, linestyle="--", alpha=0.4)

    axes[2].set_ylabel("Active Nodes Used")
    axes[2].set_xlabel("Time step")
    axes[2].grid(True, linestyle="--", alpha=0.4)

    fig.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=200)
    plt.close(fig)
    return out_path


def generate_all_plots(sim_dir: str | Path, out_dir: str | Path) -> List[Path]:
    """Generate all Phase 2 comparison plots from CSV outputs in `sim_dir`."""
    sim_path = Path(sim_dir)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    summary_rows = _read_csv(sim_path / "sim_summary.csv")
    scal_csv = sim_path / "ilp_scalability.csv"
    scal_rows = _read_csv(scal_csv) if scal_csv.exists() else []

    generated: List[Path] = []

    # 1. Modelled interference vs scale
    fig, ax = plt.subplots(figsize=(8, 4.8))
    _grouped_bar_panel(
        ax,
        summary_rows,
        "mean_interference",
        ylabel="Mean modelled pairwise interference per step",
        title="Modelled Pairwise Interference vs. Cluster Scale (mean ± std)",
    )
    ax.legend(ncol=2, fontsize=9)
    fig.tight_layout()
    p = out_path / "interference_vs_scale.png"
    fig.savefig(p, dpi=200)
    plt.close(fig)
    generated.append(p)

    # 2. Migrations (count & memory-proportional cost) vs scale
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.8))
    _grouped_bar_panel(
        axes[0],
        summary_rows,
        "total_migrations",
        ylabel="Total migrations over run",
        title="Migration Count vs. Scale (mean ± std)",
    )
    _grouped_bar_panel(
        axes[1],
        summary_rows,
        "total_migration_cost",
        ylabel="Total migration cost (GiB moved)",
        title="Memory-Proportional Migration Cost vs. Scale (mean ± std)",
    )
    axes[0].legend(fontsize=8)
    fig.tight_layout()
    p = out_path / "migrations_vs_scale.png"
    fig.savefig(p, dpi=200)
    plt.close(fig)
    generated.append(p)

    # 3. Nodes used vs scale
    fig, ax = plt.subplots(figsize=(8, 4.8))
    _grouped_bar_panel(
        ax,
        summary_rows,
        "mean_nodes_used",
        ylabel="Mean active nodes used",
        title="Active Nodes Used vs. Cluster Scale (mean ± std)",
    )
    ax.legend(ncol=2, fontsize=9)
    fig.tight_layout()
    p = out_path / "nodes_used_vs_scale.png"
    fig.savefig(p, dpi=200)
    plt.close(fig)
    generated.append(p)

    # 4. Solve time vs scale (+ raw ILP scalability panel if available)
    if scal_rows:
        fig, axes = plt.subplots(1, 2, figsize=(12.5, 4.8))
        _grouped_bar_panel(
            axes[0],
            summary_rows,
            "mean_solve_time_sec",
            ylabel="Mean solve time per re-opt (s, log scale)",
            title="Experiment Solve Time (greedy fallback at N > 25)",
            log_y=True,
        )
        axes[0].legend(fontsize=8)
        _plot_scalability_panel(axes[1], scal_rows)
    else:
        fig, ax = plt.subplots(figsize=(8, 4.8))
        _grouped_bar_panel(
            ax,
            summary_rows,
            "mean_solve_time_sec",
            ylabel="Mean solve time per re-opt (s, log scale)",
            title="Solve Time vs. Cluster Scale",
            log_y=True,
        )
        ax.legend(fontsize=8)
    fig.tight_layout()
    p = out_path / "solve_time_vs_scale.png"
    fig.savefig(p, dpi=200)
    plt.close(fig)
    generated.append(p)

    # 5. Combined 2x2 summary dashboard
    fig, axes = plt.subplots(2, 2, figsize=(13, 9))
    _grouped_bar_panel(
        axes[0, 0], summary_rows, "mean_interference", "Mean modelled interference", "Modelled Pairwise Interference"
    )
    _grouped_bar_panel(
        axes[0, 1],
        summary_rows,
        "total_migration_cost",
        "Total migration cost (GiB)",
        "Migration Cost (Memory-Proportional)",
    )
    _grouped_bar_panel(
        axes[1, 0], summary_rows, "mean_nodes_used", "Mean nodes used", "Active Nodes Used"
    )
    _grouped_bar_panel(
        axes[1, 1],
        summary_rows,
        "mean_solve_time_sec",
        "Mean solve time (s, log)",
        "Solve Time (with fallback at N > 25)",
        log_y=True,
    )
    handles, labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", ncol=len(labels), fontsize=9, frameon=False)
    fig.tight_layout(rect=(0, 0, 1, 0.95))
    p = out_path / "summary_dashboard.png"
    fig.savefig(p, dpi=200)
    plt.close(fig)
    generated.append(p)

    # 6. Representative per-step trace plot if trace CSVs exist
    trace_files: Dict[str, Path] = {}
    for m in ALL_METHODS:
        matches = sorted(sim_path.glob(f"trace_*_{m}.csv"))
        if matches:
            trace_files[m] = matches[0]
    if trace_files:
        p = plot_step_traces(
            trace_files,
            out_path / "step_traces_sim.png",
            title="Representative 100-Step Trajectory (Scale=10, Seed=0)",
        )
        generated.append(p)

    return generated


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Plot simulation or Kubernetes results.")
    parser.add_argument("--sim-dir", type=str, default="results/sim")
    parser.add_argument("--out-dir", type=str, default="results/plots")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    paths = generate_all_plots(args.sim_dir, args.out_dir)
    print("Generated plots:")
    for p in paths:
        print(f"  - {p}")


if __name__ == "__main__":
    main()
