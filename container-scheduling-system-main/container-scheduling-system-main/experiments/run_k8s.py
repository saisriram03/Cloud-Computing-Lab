"""Phase 4: Real Kubernetes (kind) multi-seed adaptation experiment.

Deploys stateless workload Deployments (`replicas=1`, explicit requests & limits)
onto the 3-worker `kind` cluster, drives a 4-phase sudden-load-jump scenario
(Calm -> Burst A -> Burst B -> Recovery) without restarting pods, reads live
usage from `metrics-server` AND actual achieved CPU throughput (`ops_per_core`)
from `/tmp/throughput.json`, applies placements/migrations by patching Deployment
`nodeSelector`, and aggregates mean ± std across multiple seeds.

Example:
    python -m experiments.run_k8s --seeds 42 43 44 --steps 12 --containers 8 --settle-seconds 10 --interference proxy
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from experiments.plot_results import METHOD_COLORS, METHOD_LABELS, plot_step_traces
from src.baselines import ALL_METHODS
from src.config import load_config
from src.controller import make_controller
from src.k8s_adapter import APP_LABEL_KEY, APP_LABEL_VAL, K8sAdapter
from src.metrics import summarize_run


def build_k8s_burst_schedule(
    num_containers: int = 8,
    num_steps: int = 12,
    seed: int = 42,
) -> List[Dict[str, Dict[str, Any]]]:
    """Build a 4-phase workload schedule with sudden load jumps that force adaptation.

    Phases (for default 12 steps):
      - Steps 0..2  (Calm):     moderate load (~0.30-0.45 CPU), fits on 1-2 nodes.
      - Steps 3..5  (Burst A):  first half of pods spike to ~0.95-1.15 CPU, overloading
                                a 2-node layout and raising proxy interference.
      - Steps 6..8  (Burst B):  first half cools down; second half spikes to ~0.95-1.15 CPU.
      - Steps 9..11 (Recovery): all pods return to calm load (tests consolidation vs restraint).
    """
    rng = np.random.default_rng(seed)
    profiles = ["cpu-heavy", "mem-heavy", "mixed", "light"]
    assigned = [profiles[i % len(profiles)] for i in range(num_containers)]
    rng.shuffle(assigned)

    cids = [f"c{i}" for i in range(num_containers)]
    perm = list(cids)
    rng.shuffle(perm)
    half = max(1, num_containers // 2)
    group_a = set(perm[:half])
    group_b = set(perm[half:])

    q1 = max(1, num_steps // 4)
    q2 = max(q1 + 1, num_steps // 2)
    q3 = max(q2 + 1, (3 * num_steps) // 4)

    schedule: List[Dict[str, Dict[str, Any]]] = []
    for step in range(num_steps):
        snap: Dict[str, Dict[str, Any]] = {}
        for idx, cid in enumerate(cids):
            if step < q1:
                # Calm initial phase
                cpu = float(rng.uniform(0.28, 0.45))
                mem = float(rng.uniform(80.0, 150.0))
            elif step < q2:
                # Burst A
                if cid in group_a:
                    cpu = float(rng.uniform(0.95, 1.15))
                    mem = float(rng.uniform(190.0, 260.0))
                else:
                    cpu = float(rng.uniform(0.22, 0.36))
                    mem = float(rng.uniform(80.0, 130.0))
            elif step < q3:
                # Burst B
                if cid in group_b:
                    cpu = float(rng.uniform(0.95, 1.15))
                    mem = float(rng.uniform(190.0, 260.0))
                else:
                    cpu = float(rng.uniform(0.22, 0.36))
                    mem = float(rng.uniform(80.0, 130.0))
            else:
                # Recovery
                cpu = float(rng.uniform(0.26, 0.42))
                mem = float(rng.uniform(80.0, 145.0))

            snap[cid] = {
                "cpu": round(cpu, 3),
                "mem": round(mem, 1),
                "profile": assigned[idx],
            }
        schedule.append(snap)
    return schedule


def _wait_for_clean_namespace(adapter: K8sAdapter, timeout_sec: float = 60.0) -> None:
    """Wait until all previous study pods have been terminated."""
    deadline = time.perf_counter() + timeout_sec
    while time.perf_counter() < deadline:
        pods = adapter.core_api.list_namespaced_pod(
            adapter.namespace, label_selector=f"{APP_LABEL_KEY}={APP_LABEL_VAL}"
        ).items
        if not pods:
            return
        time.sleep(1.0)


def plot_k8s_summary(summary_rows: Sequence[Mapping[str, Any]], out_path: Path) -> Path:
    """Plot a 2x2 comparison with mean ± std error bars across real Kubernetes seeds."""
    methods = [str(r["method"]) for r in summary_rows]
    labels = [METHOD_LABELS.get(m, m) for m in methods]
    colors = [METHOD_COLORS.get(m, "#1f77b4") for m in methods]
    x = np.arange(len(methods))
    num_seeds = int(summary_rows[0]["num_seeds"]) if summary_rows else 1

    fig, axes = plt.subplots(2, 2, figsize=(12.5, 8.4))
    panels = [
        (axes[0, 0], "mean_interference", "Mean modelled interference", "Modelled Interference (Real kind Cluster)"),
        (axes[0, 1], "total_migrations", "Total pod migrations (restarts)", "Pod Migrations Applied via API"),
        (axes[1, 0], "mean_nodes_used", "Mean active worker nodes", "Active Worker Nodes Used"),
        (axes[1, 1], "mean_ops_per_core_k", "Measured throughput (k ops/s/core)", "Actual Measured Pod Throughput"),
    ]
    for ax, col, ylabel, title in panels:
        means = [float(r[f"{col}_mean"]) for r in summary_rows]
        stds = [float(r[f"{col}_std"]) for r in summary_rows]
        lower = [min(m, s) for m, s in zip(means, stds)]
        bars = ax.bar(
            x, means, yerr=[lower, stds], capsize=4,
            color=colors, edgecolor="black", linewidth=0.6,
        )
        ax.set_xticks(x)
        ax.set_xticklabels(labels, rotation=18, ha="right", fontsize=9)
        ax.set_ylabel(ylabel)
        ax.set_title(title)
        ax.grid(axis="y", linestyle="--", alpha=0.4)
        for bar, val, sd in zip(bars, means, stds):
            txt = f"{val:.2f}" if num_seeds == 1 else f"{val:.2f}±{sd:.2f}"
            ax.annotate(
                txt,
                (bar.get_x() + bar.get_width() / 2.0, bar.get_height() + sd),
                textcoords="offset points",
                xytext=(0, 4),
                ha="center",
                fontsize=7.8,
            )

    fig.suptitle(
        f"Phase 4: Real Kubernetes (kind, 3 workers, {num_seeds} seeds) — Adaptation Scenario",
        fontsize=13,
    )
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=200)
    plt.close(fig)
    return out_path


def run_k8s_experiment(
    methods: Sequence[str] = ALL_METHODS,
    seeds: Sequence[int] = (42, 43, 44),
    num_containers: int = 8,
    num_steps: int = 12,
    settle_seconds: float = 10.0,
    interference_source: str = "proxy",
    namespace: str = "placement-workloads",
    out_dir: str | Path = "results/k8s",
    plots_dir: str | Path = "results/plots",
    cleanup_after: bool = True,
) -> Dict[str, Any]:
    """Run all requested placement methods across multiple seeds on the live kind cluster."""
    t_start = time.perf_counter()
    cfg = copy.deepcopy(load_config())
    cfg["interference"]["source"] = interference_source
    cfg["interference"]["matrix_path"] = "data/measured_interference.json"
    cfg["ilp"]["time_limit_seconds"] = 3

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    plots_path = Path(plots_dir)
    plots_path.mkdir(parents=True, exist_ok=True)

    adapter = K8sAdapter(namespace=namespace)
    workers = adapter.list_worker_nodes()
    if not workers:
        raise RuntimeError("No Kubernetes worker nodes found. Run k8s/setup_cluster.ps1 first.")

    default_cpu = float(cfg["cluster"]["default_node_cpu"])
    default_mem = float(cfg["cluster"]["default_node_mem_mib"])
    nodes = {w: {"cpu": default_cpu, "mem": default_mem} for w in workers}
    print(
        f"Connected to kind cluster: workers={workers}, logical_cap={default_cpu} CPU / {default_mem} MiB, "
        f"seeds={list(seeds)}, steps={num_steps}, pods={num_containers}, interference={interference_source}",
        flush=True,
    )

    run_rows: List[Dict[str, Any]] = []
    first_seed_traces: Dict[str, Path] = {}

    for seed in seeds:
        schedule = build_k8s_burst_schedule(
            num_containers=num_containers,
            num_steps=num_steps,
            seed=int(seed),
        )
        for method in methods:
            print(
                f"\n=== [seed={seed}] method={method} ({num_containers} pods, {num_steps} steps) ===",
                flush=True,
            )
            adapter.delete_all_workloads()
            _wait_for_clean_namespace(adapter)

            # Deploy initial workloads consolidated onto the first worker so every method
            # starts from the exact same reproducible cluster state.
            initial_map = {cid: workers[idx % 2] for idx, cid in enumerate(sorted(schedule[0].keys()))}
            adapter.deploy_workloads(schedule[0], initial_placement=initial_map)
            adapter.wait_for_placement_ready(initial_map, timeout_sec=60.0)
            time.sleep(settle_seconds)

            ctrl = make_controller(method, adapter=adapter, config=cfg, seed=int(seed))
            ctrl.nodes = nodes
            csv_file = out_path / f"k8s_seed{seed}_{method}.csv"
            step_ops_per_core: List[float] = []

            def _log_step(idx: int, m, migs: List[str]) -> None:
                tp = adapter.get_pod_throughput()
                avg_opc = (
                    float(np.mean([v["ops_per_core"] for v in tp.values()]))
                    if tp
                    else 0.0
                )
                step_ops_per_core.append(avg_opc)
                print(
                    f"  step={idx:2d} | nodes={m.nodes_used} mod_interf={m.total_interference:.3f} "
                    f"migs={m.migration_count} cost={m.migration_cost:.2f} overld={m.overloaded_nodes} "
                    f"ops/core={avg_opc/1000.0:6.1f}k reopt={str(m.reoptimized):<5} t={m.solve_time_sec:.3f}s",
                    flush=True,
                )

            records = ctrl.run_scenario(
                demand_schedule=schedule,
                settle_seconds=settle_seconds,
                csv_path=csv_file,
                on_step=_log_step,
            )
            if int(seed) == int(seeds[0]):
                first_seed_traces[method] = csv_file

            s = summarize_run(records)
            valid_tp = [v for v in step_ops_per_core if v > 0]
            mean_opc_k = (float(np.mean(valid_tp)) / 1000.0) if valid_tp else 0.0
            run_rows.append(
                {
                    "seed": int(seed),
                    "method": method,
                    "steps": int(s["steps"]),
                    "mean_nodes_used": round(s["mean_nodes_used"], 4),
                    "mean_interference": round(s["mean_interference"], 4),
                    "total_migrations": int(s["total_migrations"]),
                    "total_migration_cost": round(s["total_migration_cost"], 4),
                    "total_overloaded_node_steps": int(s["total_overloaded_node_steps"]),
                    "reoptimizations": int(s["reoptimizations"]),
                    "mean_solve_time_sec": round(s["mean_solve_time_sec"], 5),
                    "mean_ops_per_core_k": round(mean_opc_k, 3),
                }
            )

    if cleanup_after:
        adapter.delete_all_workloads()

    # Save per-run CSV
    runs_csv = out_path / "k8s_runs.csv"
    with runs_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(run_rows[0].keys()))
        writer.writeheader()
        writer.writerows(run_rows)

    # Aggregate mean ± std across seeds per method
    metric_cols = (
        "mean_nodes_used",
        "mean_interference",
        "total_migrations",
        "total_migration_cost",
        "total_overloaded_node_steps",
        "reoptimizations",
        "mean_solve_time_sec",
        "mean_ops_per_core_k",
    )
    summary_rows: List[Dict[str, Any]] = []
    for method in methods:
        sub = [r for r in run_rows if r["method"] == method]
        row: Dict[str, Any] = {"method": method, "num_seeds": len(sub), "steps": num_steps}
        for col in metric_cols:
            vals = np.array([float(r[col]) for r in sub], dtype=float)
            ddof = 1 if len(vals) > 1 else 0
            row[f"{col}_mean"] = round(float(np.mean(vals)), 5)
            row[f"{col}_std"] = round(float(np.std(vals, ddof=ddof)), 5)
        summary_rows.append(row)

    summary_csv = out_path / "k8s_summary.csv"
    with summary_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(summary_rows[0].keys()))
        writer.writeheader()
        writer.writerows(summary_rows)

    elapsed = time.perf_counter() - t_start
    metadata = {
        "cluster_workers": workers,
        "logical_node_cpu": default_cpu,
        "logical_node_mem_mib": default_mem,
        "headroom_ratio": cfg["cluster"]["headroom_ratio"],
        "num_containers": num_containers,
        "num_steps": num_steps,
        "seeds": [int(s) for s in seeds],
        "settle_seconds": settle_seconds,
        "interference_source": interference_source,
        "scenario": "4-phase sudden load jumps (Calm -> Burst A -> Burst B -> Recovery)",
        "weights": cfg["ilp"]["weights"],
        "change_threshold": cfg["simulation"]["change_threshold"],
        "hysteresis_steps": cfg["simulation"]["hysteresis_steps"],
        "total_wall_time_sec": round(elapsed, 2),
    }
    (out_path / "k8s_metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    # Generate plots
    plot_k8s_summary(summary_rows, plots_path / "k8s_comparison.png")
    if first_seed_traces:
        plot_step_traces(
            first_seed_traces,
            plots_path / "step_traces_k8s.png",
            title=f"Phase 4: Real Kubernetes Adaptation Trajectory (Seed={seeds[0]}, {num_containers} pods, Burst A@3 / Burst B@6)",
        )

    print(f"\n=== Phase 4 Real Kubernetes Summary ({len(seeds)} seeds, {elapsed:.1f}s) ===")
    print(
        f"{'Method':<20} {'Nodes':>12} {'Mod.Interf':>14} {'Migs':>12} "
        f"{'MigCost':>12} {'Ops/Core(k)':>14} {'SolveT(s)':>13}"
    )
    print("-" * 102)
    for r in summary_rows:
        print(
            f"{r['method']:<20} "
            f"{r['mean_nodes_used_mean']:>5.2f}±{r['mean_nodes_used_std']:<5.2f} "
            f"{r['mean_interference_mean']:>6.2f}±{r['mean_interference_std']:<6.2f} "
            f"{r['total_migrations_mean']:>5.1f}±{r['total_migrations_std']:<5.1f} "
            f"{r['total_migration_cost_mean']:>5.2f}±{r['total_migration_cost_std']:<5.2f} "
            f"{r['mean_ops_per_core_k_mean']:>6.1f}±{r['mean_ops_per_core_k_std']:<6.1f} "
            f"{r['mean_solve_time_sec_mean']:>6.3f}±{r['mean_solve_time_sec_std']:<5.3f}"
        )

    return {"runs": run_rows, "summary": summary_rows, "metadata": metadata}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run Phase 4 multi-seed real Kubernetes adaptation experiment.")
    parser.add_argument("--seeds", type=int, nargs="+", default=[42, 43, 44])
    parser.add_argument("--steps", type=int, default=12)
    parser.add_argument("--containers", type=int, default=8)
    parser.add_argument("--settle-seconds", type=float, default=10.0)
    parser.add_argument("--interference", choices=("proxy", "matrix"), default="proxy")
    parser.add_argument("--namespace", type=str, default="placement-workloads")
    parser.add_argument("--out-dir", type=str, default="results/k8s")
    parser.add_argument("--plots-dir", type=str, default="results/plots")
    parser.add_argument("--keep-workloads", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    run_k8s_experiment(
        seeds=args.seeds,
        num_containers=args.containers,
        num_steps=args.steps,
        settle_seconds=args.settle_seconds,
        interference_source=args.interference,
        namespace=args.namespace,
        out_dir=args.out_dir,
        plots_dir=args.plots_dir,
        cleanup_after=not args.keep_workloads,
    )


if __name__ == "__main__":
    main()
