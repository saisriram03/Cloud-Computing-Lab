"""Tests for Phase 2 experiment runner and plotting script."""

import json

from experiments.plot_results import generate_all_plots
from experiments.run_sim import run_experiments
from experiments.sweep_weights import run_w3_sweep


def test_run_experiments_and_plots_mini_end_to_end(tmp_path):
    sim_dir = tmp_path / "sim"
    plots_dir = tmp_path / "plots"

    out = run_experiments(
        scales=[10],
        num_seeds=2,
        seed_start=0,
        num_steps=5,
        time_limit_seconds=2,
        max_ilp_containers=25,
        workers=1,
        out_dir=sim_dir,
        run_scalability_probe=True,
        scalability_scales=[10],
        scalability_seeds=1,
        scalability_time_limit=2,
    )
    assert len(out["runs"]) == 2 * 5  # 2 seeds * 5 methods
    assert len(out["summary"]) == 5
    assert len(out["scalability"]) == 2  # init + reopt

    assert (sim_dir / "sim_runs.csv").exists()
    assert (sim_dir / "sim_summary.csv").exists()
    assert (sim_dir / "ilp_scalability.csv").exists()
    meta_path = sim_dir / "run_metadata.json"
    assert meta_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["seeds"] == [0, 1]
    assert meta["scales"] == [10]

    plots = generate_all_plots(sim_dir, plots_dir)
    assert len(plots) == 6
    for p in plots:
        assert p.exists() and p.stat().st_size > 1000


def test_w3_sweep_mini(tmp_path):
    summary = run_w3_sweep(
        w3_values=(0.0, 5.0),
        scale=10,
        num_seeds=2,
        num_steps=5,
        time_limit_seconds=2,
        workers=1,
        out_dir=tmp_path,
        plot_out=tmp_path / "sweep.png",
    )
    assert len(summary) == 2
    assert (tmp_path / "w3_sweep_summary.csv").exists()
    assert (tmp_path / "sweep.png").exists()
