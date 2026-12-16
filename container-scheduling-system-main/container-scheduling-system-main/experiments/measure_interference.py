"""Phase 3: Measure real pairwise container interference using Docker + stress-ng.

Methodology:
1. Pin containers to a shared CPU core slice (default `--cpuset-cpus=0-1`) so
   co-located containers genuinely contend for the same CPU/cache/memory slice
   rather than drifting onto unrelated host cores.
2. Run each workload profile alone (R >= 3 repeats) to establish baseline
   throughput (`bogo ops/s` reported by `stress-ng --metrics-brief`).
3. Run all 10 unordered profile pairs simultaneously (R >= 3 repeats each) and
   record each container's fractional slowdown relative to its solo baseline:
       slowdown(A | B) = max(0, (baseline_A - colocated_A) / baseline_A)
   Pairwise penalty = slowdown(A | B) + slowdown(B | A).
4. Report mean, standard deviation, and coefficient of variation (CV), honestly
   flagging if measurements are too noisy to trust.
5. Save `data/measured_interference.json` (directly loadable by `src/interference.py`),
   raw CSVs, and a 4x4 annotated heatmap PNG.
"""

from __future__ import annotations

import argparse
import csv
import itertools
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_IMAGE = "placement-workload:v1"

PROFILE_ORDER = ("cpu-heavy", "mem-heavy", "mixed", "light")


def build_profile_commands(duration_sec: int) -> Dict[str, List[str]]:
    """Return `stress-ng` CLI commands for each of the 4 workload profiles."""
    t = f"{int(duration_sec)}s"
    return {
        "cpu-heavy": [
            "stress-ng", "--cpu", "2", "--cpu-method", "matrixprod",
            "--timeout", t, "--metrics-brief",
        ],
        "mem-heavy": [
            "stress-ng", "--vm", "2", "--vm-bytes", "256M", "--vm-method", "write64",
            "--timeout", t, "--metrics-brief",
        ],
        "mixed": [
            "stress-ng", "--cpu", "1", "--cpu-method", "matrixprod",
            "--vm", "1", "--vm-bytes", "128M", "--vm-method", "write64",
            "--timeout", t, "--metrics-brief",
        ],
        "light": [
            "stress-ng", "--cpu", "1", "--cpu-method", "matrixprod", "--cpu-load", "25",
            "--timeout", t, "--metrics-brief",
        ],
    }


def parse_stress_ng_metrics(output: str) -> Dict[str, float]:
    """Parse `stress-ng --metrics-brief` output into `{stressor: bogo_ops_per_sec_real}`.

    Example stress-ng line:
      stress-ng: metrc: [1] cpu             45123      6.01     11.98      0.01      7507.99      3763.39
    Columns after stressor name:
      bogo_ops, real_time, usr_time, sys_time, bogo_ops_s_real, bogo_ops_s_usr_sys
    """
    metrics: Dict[str, float] = {}
    pattern = re.compile(
        r"stress-ng:\s+(?:metrc|info):\s+\[\d+\]\s+([a-zA-Z0-9_-]+)\s+"
        r"(\d+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)"
    )
    for line in output.splitlines():
        match = pattern.search(line)
        if match:
            stressor = match.group(1)
            if stressor.lower() in ("stressor", "bogo"):
                continue
            bogo_ops_real = float(match.group(6))
            metrics[stressor] = bogo_ops_real
    return metrics


def compute_slowdown(
    baseline_metrics: Mapping[str, float],
    colocated_metrics: Mapping[str, float],
) -> float:
    """Compute fractional slowdown averaged over a profile's stressors (clamped >= 0)."""
    shared = [s for s in baseline_metrics if s in colocated_metrics and baseline_metrics[s] > 0]
    if not shared:
        raise ValueError(
            f"No overlapping positive stressors between baseline={baseline_metrics} "
            f"and colocated={colocated_metrics}"
        )
    slowdowns = [
        max(0.0, (baseline_metrics[s] - colocated_metrics[s]) / baseline_metrics[s])
        for s in shared
    ]
    return float(np.mean(slowdowns))


def ensure_workload_image(image: str = DEFAULT_IMAGE) -> None:
    """Build the lightweight alpine+stress-ng Docker image if missing."""
    check = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
        text=True,
    )
    if check.returncode == 0:
        return
    dockerfile_dir = REPO_ROOT / "docker"
    print(f"Building Docker image {image} from {dockerfile_dir} ...", flush=True)
    subprocess.run(
        ["docker", "build", "-t", image, str(dockerfile_dir)],
        check=True,
    )


def _run_docker_stress(
    image: str,
    cmd: Sequence[str],
    cpuset: str,
    mem_limit: str = "512m",
) -> Dict[str, float]:
    """Run one stress-ng container pinned to `cpuset` and return parsed metrics."""
    docker_cmd = [
        "docker", "run", "--rm",
        f"--cpuset-cpus={cpuset}",
        f"--memory={mem_limit}",
        image,
        *cmd,
    ]
    proc = subprocess.run(docker_cmd, capture_output=True, text=True, check=True)
    combined_out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    parsed = parse_stress_ng_metrics(combined_out)
    if not parsed:
        raise RuntimeError(
            f"Failed to parse stress-ng metrics from output:\n{combined_out[:800]}"
        )
    return parsed


def plot_interference_heatmap(
    pair_stats: Mapping[str, Mapping[str, float]],
    out_path: Path,
) -> Path:
    """Plot a 4x4 annotated heatmap of measured pairwise interference (mean ± std)."""
    n = len(PROFILE_ORDER)
    mat_mean = np.zeros((n, n), dtype=float)
    mat_std = np.zeros((n, n), dtype=float)

    for i, a in enumerate(PROFILE_ORDER):
        for j, b in enumerate(PROFILE_ORDER):
            key = f"{a}|{b}" if f"{a}|{b}" in pair_stats else f"{b}|{a}"
            if key in pair_stats:
                mat_mean[i, j] = float(pair_stats[key]["penalty_mean"])
                mat_std[i, j] = float(pair_stats[key]["penalty_std"])

    fig, ax = plt.subplots(figsize=(6.8, 5.6))
    im = ax.imshow(mat_mean, cmap="YlOrRd", vmin=0.0)
    ax.set_xticks(range(n))
    ax.set_yticks(range(n))
    ax.set_xticklabels(PROFILE_ORDER, rotation=25, ha="right")
    ax.set_yticklabels(PROFILE_ORDER)
    ax.set_title("Measured Pairwise Interference (Combined Slowdown, mean ± std)")

    max_val = float(np.max(mat_mean)) if np.max(mat_mean) > 0 else 1.0
    for i in range(n):
        for j in range(n):
            color = "white" if mat_mean[i, j] > 0.6 * max_val else "black"
            ax.text(
                j, i, f"{mat_mean[i, j]:.2f}\n±{mat_std[i, j]:.2f}",
                ha="center", va="center", color=color, fontsize=9, fontweight="bold",
            )

    cbar = fig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
    cbar.set_label("Combined fractional slowdown (A + B)")
    fig.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=200)
    plt.close(fig)
    return out_path


def run_measurements(
    repeats: int = 3,
    duration_sec: int = 6,
    cpuset: str = "0-1",
    image: str = DEFAULT_IMAGE,
    json_out: str | Path = "data/measured_interference.json",
    results_dir: str | Path = "results/interference",
    plot_out: str | Path = "results/plots/measured_interference_heatmap.png",
) -> Dict[str, Any]:
    """Execute solo baselines + all 10 unordered pair tests in Docker."""
    if repeats < 3:
        raise ValueError("Phase 3 requires at least 3 repeats per measurement.")

    ensure_workload_image(image)
    commands = build_profile_commands(duration_sec)
    raw_rows: List[Dict[str, Any]] = []

    # 1. Solo baselines
    print(f"Running solo baselines (repeats={repeats}, duration={duration_sec}s, cpuset={cpuset})...", flush=True)
    solo_samples: Dict[str, List[Dict[str, float]]] = {p: [] for p in PROFILE_ORDER}
    for prof in PROFILE_ORDER:
        for rep in range(repeats):
            m = _run_docker_stress(image, commands[prof], cpuset=cpuset)
            solo_samples[prof].append(m)
            for stressor, val in m.items():
                raw_rows.append({
                    "kind": "solo",
                    "pair": prof,
                    "profile_a": prof,
                    "profile_b": "",
                    "repeat": rep,
                    "side": "solo",
                    "stressor": stressor,
                    "bogo_ops_s": round(val, 4),
                    "slowdown": 0.0,
                })
            time.sleep(0.5)

    baseline_means: Dict[str, Dict[str, float]] = {}
    baseline_cvs: Dict[str, float] = {}
    print("\nSolo Baselines (bogo ops/s real-time):")
    for prof in PROFILE_ORDER:
        stressors = list(solo_samples[prof][0].keys())
        baseline_means[prof] = {}
        cvs = []
        for st in stressors:
            vals = np.array([s[st] for s in solo_samples[prof]], dtype=float)
            mean_v = float(np.mean(vals))
            std_v = float(np.std(vals, ddof=1))
            cv = std_v / mean_v if mean_v > 0 else 0.0
            baseline_means[prof][st] = mean_v
            cvs.append(cv)
            print(f"  {prof:<10} [{st:<3}]: {mean_v:>10.2f} ± {std_v:<8.2f} (CV={100*cv:.1f}%)")
        baseline_cvs[prof] = float(np.mean(cvs))

    # 2. All 10 unordered pairs (including self-pairs like cpu-heavy|cpu-heavy)
    pairs = list(itertools.combinations_with_replacement(PROFILE_ORDER, 2))
    pair_stats: Dict[str, Dict[str, float]] = {}
    pair_matrix_values: Dict[str, float] = {}

    print(f"\nRunning {len(pairs)} co-located pairs (repeats={repeats})...", flush=True)
    for prof_a, prof_b in pairs:
        key = f"{prof_a}|{prof_b}"
        sd_a_list: List[float] = []
        sd_b_list: List[float] = []
        pen_list: List[float] = []

        for rep in range(repeats):
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_a = pool.submit(_run_docker_stress, image, commands[prof_a], cpuset)
                fut_b = pool.submit(_run_docker_stress, image, commands[prof_b], cpuset)
                met_a = fut_a.result()
                met_b = fut_b.result()

            sd_a = compute_slowdown(baseline_means[prof_a], met_a)
            sd_b = compute_slowdown(baseline_means[prof_b], met_b)
            pen = sd_a + sd_b
            sd_a_list.append(sd_a)
            sd_b_list.append(sd_b)
            pen_list.append(pen)

            for st, val in met_a.items():
                raw_rows.append({
                    "kind": "pair", "pair": key, "profile_a": prof_a, "profile_b": prof_b,
                    "repeat": rep, "side": "A", "stressor": st,
                    "bogo_ops_s": round(val, 4), "slowdown": round(sd_a, 6),
                })
            for st, val in met_b.items():
                raw_rows.append({
                    "kind": "pair", "pair": key, "profile_a": prof_a, "profile_b": prof_b,
                    "repeat": rep, "side": "B", "stressor": st,
                    "bogo_ops_s": round(val, 4), "slowdown": round(sd_b, 6),
                })
            time.sleep(0.5)

        pen_arr = np.array(pen_list, dtype=float)
        pen_mean = float(np.mean(pen_arr))
        pen_std = float(np.std(pen_arr, ddof=1))
        pen_cv = (pen_std / pen_mean) if pen_mean > 0.05 else 0.0

        pair_stats[key] = {
            "slowdown_a_mean": round(float(np.mean(sd_a_list)), 4),
            "slowdown_a_std": round(float(np.std(sd_a_list, ddof=1)), 4),
            "slowdown_b_mean": round(float(np.mean(sd_b_list)), 4),
            "slowdown_b_std": round(float(np.std(sd_b_list, ddof=1)), 4),
            "penalty_mean": round(pen_mean, 4),
            "penalty_std": round(pen_std, 4),
            "penalty_cv": round(pen_cv, 4),
        }
        pair_matrix_values[key] = round(pen_mean, 4)
        print(
            f"  {key:<22}: sd_A={np.mean(sd_a_list):.3f}±{np.std(sd_a_list, ddof=1):.3f}, "
            f"sd_B={np.mean(sd_b_list):.3f}±{np.std(sd_b_list, ddof=1):.3f} -> "
            f"penalty={pen_mean:.3f}±{pen_std:.3f}",
            flush=True,
        )

    # Honest noise assessment
    max_baseline_cv = max(baseline_cvs.values())
    nonzero_cvs = [v["penalty_cv"] for v in pair_stats.values() if v["penalty_mean"] > 0.05]
    median_pair_cv = float(np.median(nonzero_cvs)) if nonzero_cvs else 0.0
    is_noisy = (max_baseline_cv > 0.15) or (median_pair_cv > 0.25)
    verdict = (
        "NOISY — high variance detected on shared laptop CPU; treat measured penalties cautiously or fall back to proxy mode."
        if is_noisy
        else "USABLE — low-to-moderate variance across repeats on pinned CPU slice; measured matrix captures clear contention differences."
    )
    print(f"\nNoise Assessment: max_baseline_CV={100*max_baseline_cv:.1f}%, "
          f"median_pair_CV={100*median_pair_cv:.1f}% -> {verdict}")

    # Save CSVs & JSON
    res_dir = Path(results_dir)
    res_dir.mkdir(parents=True, exist_ok=True)
    raw_csv = res_dir / "raw_measurements.csv"
    with raw_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["kind", "pair", "profile_a", "profile_b", "repeat", "side", "stressor", "bogo_ops_s", "slowdown"],
        )
        writer.writeheader()
        writer.writerows(raw_rows)

    summary_csv = res_dir / "pair_summary.csv"
    with summary_csv.open("w", newline="", encoding="utf-8") as f:
        fields = [
            "pair", "slowdown_a_mean", "slowdown_a_std",
            "slowdown_b_mean", "slowdown_b_std",
            "penalty_mean", "penalty_std", "penalty_cv",
        ]
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for key, st in pair_stats.items():
            writer.writerow({"pair": key, **st})

    payload = {
        "_comment": "Real pairwise slowdown matrix measured via Docker + stress-ng (Phase 3).",
        "mode": "by_profile",
        "measurement_config": {
            "image": image,
            "cpuset": cpuset,
            "duration_sec": duration_sec,
            "repeats": repeats,
        },
        "baseline_bogo_ops_s": baseline_means,
        "baseline_cv": {k: round(v, 4) for k, v in baseline_cvs.items()},
        "noise_assessment": {
            "max_baseline_cv": round(max_baseline_cv, 4),
            "median_pair_cv": round(median_pair_cv, 4),
            "is_noisy": is_noisy,
            "verdict": verdict,
        },
        "pair_stats": pair_stats,
        "pairs": pair_matrix_values,
    }
    json_path = Path(json_out)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    plot_interference_heatmap(pair_stats, Path(plot_out))
    print(f"Saved measured matrix to {json_path}, CSVs to {res_dir}, heatmap to {plot_out}")
    return payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Measure real pairwise container interference in Docker.")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--duration", type=int, default=6)
    parser.add_argument("--cpuset", type=str, default="0-1")
    parser.add_argument("--image", type=str, default=DEFAULT_IMAGE)
    parser.add_argument("--json-out", type=str, default="data/measured_interference.json")
    parser.add_argument("--results-dir", type=str, default="results/interference")
    parser.add_argument("--plot-out", type=str, default="results/plots/measured_interference_heatmap.png")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    run_measurements(
        repeats=args.repeats,
        duration_sec=args.duration,
        cpuset=args.cpuset,
        image=args.image,
        json_out=args.json_out,
        results_dir=args.results_dir,
        plot_out=args.plot_out,
    )


if __name__ == "__main__":
    main()
