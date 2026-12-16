"""Unit tests for metric evaluation and CSV export."""

from src.metrics import (
    count_overloaded_nodes,
    evaluate_step,
    load_metrics_csv,
    save_metrics_csv,
    summarize_run,
)


def test_overloaded_nodes_detection():
    nodes = {
        "node-0": {"cpu": 4.0, "mem": 4096.0},
        "node-1": {"cpu": 4.0, "mem": 4096.0},
    }
    containers = {
        "c0": {"cpu": 2.5, "mem": 1024.0},
        "c1": {"cpu": 2.0, "mem": 1024.0},  # total on node-0: 4.5 CPU (> 4.0)
        "c2": {"cpu": 3.5, "mem": 1024.0},  # on node-1: 3.5 CPU (> 3.2 headroom, <= 4.0 logical)
    }
    placement = {"c0": "node-0", "c1": "node-0", "c2": "node-1"}

    assert count_overloaded_nodes(placement, containers, nodes, capacity_ratio=1.0) == 1
    assert count_overloaded_nodes(placement, containers, nodes, capacity_ratio=0.80) == 2


def test_metrics_csv_roundtrip_and_summary(tmp_path):
    nodes = {"node-0": {"cpu": 4.0, "mem": 4096.0}, "node-1": {"cpu": 4.0, "mem": 4096.0}}
    containers = {"c0": {"cpu": 1.0, "mem": 512.0}, "c1": {"cpu": 1.0, "mem": 1024.0}}
    p0 = {"c0": "node-0", "c1": "node-0"}
    p1 = {"c0": "node-0", "c1": "node-1"}
    interf = {("c0", "c1"): 2.0}

    m0 = evaluate_step(
        step=0, method="ilp_full", seed=42, placement=p0, old_placement=None,
        containers=containers, nodes=nodes, pairwise_interference=interf,
        headroom_ratio=0.80, mem_unit_mib=1024.0, reoptimized=True,
        solve_time_sec=0.05, status="Optimal",
    )
    m1 = evaluate_step(
        step=1, method="ilp_full", seed=42, placement=p1, old_placement=p0,
        containers=containers, nodes=nodes, pairwise_interference=interf,
        headroom_ratio=0.80, mem_unit_mib=1024.0, reoptimized=True,
        solve_time_sec=0.04, status="Optimal",
    )

    csv_path = save_metrics_csv([m0, m1], tmp_path / "run.csv")
    rows = load_metrics_csv(csv_path)
    assert len(rows) == 2
    assert rows[0]["total_interference"] == "2.0"
    assert rows[1]["migration_count"] == "1"
    assert rows[1]["migration_cost"] == "1.0"

    summary = summarize_run([m0, m1])
    assert summary["total_migrations"] == 1.0
    assert summary["total_migration_cost"] == 1.0
    assert summary["mean_interference"] == 1.0
