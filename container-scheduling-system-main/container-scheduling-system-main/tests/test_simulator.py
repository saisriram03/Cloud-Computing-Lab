"""Integration tests for the dynamic simulator loop (threshold trigger, hysteresis, baselines)."""

import copy

import pytest

from src.baselines import ALL_METHODS
from src.config import build_nodes, load_config
from src.simulator import demand_exceeds_threshold, run_simulation
from src.workload import generate_workload


def test_demand_threshold_trigger_logic():
    ref = {"c0": {"cpu": 1.0, "mem": 500.0}, "c1": {"cpu": 0.5, "mem": 250.0}}
    # 10% change <= 15% threshold -> should NOT trigger
    small_change = {"c0": {"cpu": 1.10, "mem": 550.0}, "c1": {"cpu": 0.55, "mem": 250.0}}
    assert demand_exceeds_threshold(small_change, ref, threshold=0.15) is False

    # 20% change > 15% threshold -> MUST trigger
    big_change = {"c0": {"cpu": 1.20, "mem": 500.0}, "c1": {"cpu": 0.50, "mem": 250.0}}
    assert demand_exceeds_threshold(big_change, ref, threshold=0.15) is True


def test_constant_workload_never_reoptimizes_and_has_zero_migrations():
    cfg = load_config()
    trace = generate_workload(
        num_containers=8,
        num_steps=25,
        config=cfg,
        seed=5,
        drift_std=0.0,
        burst_prob=0.0,
    )
    records, _ = run_simulation(
        method="ilp_full",
        config=cfg,
        num_containers=8,
        num_steps=25,
        seed=5,
        workload_trace=trace,
    )
    assert len(records) == 25
    assert records[0].reoptimized is True
    assert all(not r.reoptimized for r in records[1:])
    assert sum(r.migration_count for r in records) == 0
    assert sum(r.migration_cost for r in records) == 0.0
    assert sum(r.overloaded_nodes for r in records) == 0


def test_hysteresis_blocks_rapid_back_and_forth_migrations():
    cfg = copy.deepcopy(load_config())
    cfg["simulation"]["change_threshold"] = 0.05
    cfg["simulation"]["hysteresis_steps"] = 5
    cfg["interference"]["source"] = "proxy"
    cfg["ilp"]["weights"]["w1_nodes"] = 10.0
    cfg["ilp"]["weights"]["w2_interference"] = 20.0
    cfg["ilp"]["weights"]["w3_migration"] = 12.0

    nodes = {"node-0": {"cpu": 4.0, "mem": 4096.0}, "node-1": {"cpu": 4.0, "mem": 4096.0}}

    # c_anchor has 1024 MiB (migration cost 12 * 1.0 = 12.0 > w1=10), so it stays anchored
    # while small c_mover (256 MiB -> migration cost 12 * 0.25 = 3.0) moves.
    # Step 0: both fit on node-0 with low combined CPU & mem -> packed on 1 node.
    # Step 1: c_mover spikes -> combined 2.5/4.0 CPU -> high interference moves c_mover.
    # Step 2: c_mover drops back -> ilp_no_migration bounces it back; ilp_full locks it!
    low = {
        "c_anchor": {"cpu": 1.0, "mem": 1024.0, "profile": "mem-heavy"},
        "c_mover": {"cpu": 0.2, "mem": 256.0, "profile": "light"},
    }
    high = {
        "c_anchor": {"cpu": 1.0, "mem": 1024.0, "profile": "mem-heavy"},
        "c_mover": {"cpu": 1.5, "mem": 256.0, "profile": "cpu-heavy"},
    }
    trace = [low, high, low, low, low, low, low]

    # With hysteresis (ilp_full): c_mover moves at step 1 and is locked at step 2
    full_recs, _ = run_simulation(
        method="ilp_full", config=cfg, nodes=nodes, workload_trace=trace
    )
    assert full_recs[1].migration_count == 1
    assert full_recs[2].migration_count == 0  # blocked by hysteresis!

    # Without hysteresis (ilp_no_migration): moves at step 1 AND immediately bounces back at step 2
    nomig_recs, _ = run_simulation(
        method="ilp_no_migration", config=cfg, nodes=nodes, workload_trace=trace
    )
    assert nomig_recs[1].migration_count == 1
    assert nomig_recs[2].migration_count == 1  # thrashing bounce-back!


@pytest.mark.parametrize("method", ALL_METHODS)
def test_all_methods_complete_100_step_simulation(method, tmp_path):
    cfg = load_config()
    nodes = build_nodes(cfg, num_containers=10)
    trace = generate_workload(num_containers=10, num_steps=100, config=cfg, seed=42)
    csv_out = tmp_path / f"{method}.csv"

    records, final_placement = run_simulation(
        method=method,
        config=cfg,
        num_containers=10,
        num_steps=100,
        seed=42,
        nodes=nodes,
        workload_trace=trace,
        csv_path=csv_out,
    )
    assert len(records) == 100
    assert len(final_placement) == 10
    assert csv_out.exists()
    # Whenever a solver actually re-optimized and returned Optimal/Heuristic, headroom held
    for rec in records:
        if rec.reoptimized and rec.status in ("Optimal", "Heuristic"):
            assert rec.over_headroom_nodes == 0
            assert rec.overloaded_nodes == 0
