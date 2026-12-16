"""Unit tests for the PuLP ILP container placement model."""

from src.interference import total_placement_interference
from src.model import compute_migration_stats, solve_placement


def _sample_nodes(n=3, cpu=4.0, mem=4096.0):
    return {f"node-{i}": {"cpu": cpu, "mem": mem} for i in range(n)}


def test_every_container_placed_once_and_headroom_respected():
    nodes = _sample_nodes(3, cpu=4.0, mem=4096.0)
    headroom = 0.80
    containers = {
        f"c{i}": {"cpu": 0.9, "mem": 700.0, "profile": "mixed"} for i in range(8)
    }
    interference = {(f"c{i}", f"c{i+1}"): 1.0 for i in range(7)}

    res = solve_placement(
        containers=containers,
        nodes=nodes,
        interference=interference,
        headroom_ratio=headroom,
    )
    assert res.placement is not None
    assert res.status == "Optimal"
    assert set(res.placement.keys()) == set(containers.keys())
    assert all(m in nodes for m in res.placement.values())

    # Check CPU and memory never exceed 80% logical headroom on any node
    for m, cap in nodes.items():
        assigned = [c for c, node in res.placement.items() if node == m]
        used_cpu = sum(containers[c]["cpu"] for c in assigned)
        used_mem = sum(containers[c]["mem"] for c in assigned)
        assert used_cpu <= headroom * cap["cpu"] + 1e-6
        assert used_mem <= headroom * cap["mem"] + 1e-6


def test_zero_migration_cost_when_nothing_changes():
    nodes = _sample_nodes(3, cpu=4.0, mem=4096.0)
    containers = {
        "c0": {"cpu": 0.8, "mem": 512.0},
        "c1": {"cpu": 0.8, "mem": 512.0},
        "c2": {"cpu": 0.5, "mem": 1024.0},
        "c3": {"cpu": 0.4, "mem": 256.0},
    }
    interference = {("c0", "c1"): 2.0, ("c2", "c3"): 0.5}

    initial = solve_placement(containers, nodes, interference=interference)
    assert initial.placement is not None

    rerun = solve_placement(
        containers,
        nodes,
        interference=interference,
        current=initial.placement,
        w3_migration=5.0,
    )
    assert rerun.placement == initial.placement
    mig_count, mig_cost = compute_migration_stats(initial.placement, rerun.placement, containers)
    assert mig_count == 0
    assert mig_cost == 0.0


def test_interference_linearization_separates_high_penalty_pair():
    nodes = _sample_nodes(2, cpu=4.0, mem=4096.0)
    containers = {
        "c0": {"cpu": 1.0, "mem": 512.0},
        "c1": {"cpu": 1.0, "mem": 512.0},
    }
    # Strong interference penalty outweighs opening a second node (w2*10 = 20 > w1 = 10)
    interference = {("c0", "c1"): 10.0}

    res = solve_placement(
        containers,
        nodes,
        interference=interference,
        w1_nodes=10.0,
        w2_interference=2.0,
        w3_migration=0.0,
    )
    assert res.placement is not None
    assert res.placement["c0"] != res.placement["c1"]
    assert total_placement_interference(res.placement, interference) == 0.0


def test_migration_cost_is_memory_proportional():
    # Node-0 holds both small_mem and large_mem; node-0 exceeds headroom after CPU growth,
    # so exactly ONE container must migrate to node-1. The ILP must move small_mem.
    nodes = _sample_nodes(2, cpu=4.0, mem=4096.0)  # headroom = 3.2 CPU
    containers = {
        "small_mem": {"cpu": 2.0, "mem": 256.0},
        "large_mem": {"cpu": 2.0, "mem": 2048.0},
    }
    current = {"small_mem": "node-0", "large_mem": "node-0"}

    res = solve_placement(
        containers,
        nodes,
        interference={},
        current=current,
        w1_nodes=10.0,
        w2_interference=0.0,
        w3_migration=5.0,
    )
    assert res.placement is not None
    assert res.placement["large_mem"] == "node-0"
    assert res.placement["small_mem"] == "node-1"
    mig_count, mig_cost = compute_migration_stats(current, res.placement, containers, mem_unit_mib=1024.0)
    assert mig_count == 1
    assert abs(mig_cost - 0.25) < 1e-6


def test_hysteresis_lock_prevents_migration_when_feasible_and_relaxes_if_overloaded():
    nodes = _sample_nodes(2, cpu=4.0, mem=4096.0)
    containers = {
        "c0": {"cpu": 1.0, "mem": 512.0},
        "c1": {"cpu": 1.0, "mem": 512.0},
    }
    current = {"c0": "node-0", "c1": "node-0"}
    interference = {("c0", "c1"): 10.0}

    # Both locked -> must stay on node-0 despite interference
    locked_res = solve_placement(
        containers,
        nodes,
        interference=interference,
        current=current,
        locked_containers={"c0", "c1"},
        w1_nodes=10.0,
        w2_interference=2.0,
        w3_migration=1.0,
    )
    assert locked_res.placement == current
    assert not locked_res.locks_relaxed

    # Now make them exceed node-0 headroom (2.0 + 2.0 = 4.0 > 3.2): locks must relax
    overloaded = {
        "c0": {"cpu": 2.0, "mem": 512.0},
        "c1": {"cpu": 2.0, "mem": 512.0},
    }
    relaxed_res = solve_placement(
        overloaded,
        nodes,
        interference={},
        current=current,
        locked_containers={"c0", "c1"},
    )
    assert relaxed_res.placement is not None
    assert relaxed_res.locks_relaxed is True
    assert relaxed_res.placement["c0"] != relaxed_res.placement["c1"]


def test_infeasible_cluster_returns_none_cleanly():
    nodes = _sample_nodes(1, cpu=2.0, mem=1024.0)  # headroom = 1.6 CPU
    containers = {"big": {"cpu": 2.0, "mem": 512.0}}
    res = solve_placement(containers, nodes)
    assert res.placement is None
    assert "Infeasible" in res.status
    assert res.solve_time_sec >= 0.0
