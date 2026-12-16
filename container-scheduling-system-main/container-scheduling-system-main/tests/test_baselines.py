"""Unit tests for First Fit, Best Fit, and ILP ablation baselines."""

import copy

import pytest

from src.baselines import (
    ALL_METHODS,
    best_fit_place,
    first_fit_place,
    greedy_fallback_place,
    make_placer,
)
from src.config import build_nodes, load_config
from src.interference import InterferenceEstimator, total_placement_interference
from src.model import compute_migration_stats


def _assert_valid_placement(placement, containers, nodes, headroom):
    assert placement is not None
    assert set(placement.keys()) == set(containers.keys())
    for m, cap in nodes.items():
        assigned = [c for c, node in placement.items() if node == m]
        assert sum(containers[c]["cpu"] for c in assigned) <= headroom * cap["cpu"] + 1e-6
        assert sum(containers[c]["mem"] for c in assigned) <= headroom * cap["mem"] + 1e-6


@pytest.mark.parametrize("method", ALL_METHODS)
def test_all_methods_respect_capacity_and_place_every_container(method):
    cfg = load_config()
    nodes = build_nodes(cfg, num_containers=10)
    headroom = cfg["cluster"]["headroom_ratio"]
    containers = {
        f"c{i}": {
            "cpu": 0.4 + 0.1 * (i % 4),
            "mem": 256.0 + 128.0 * (i % 3),
            "profile": ["cpu-heavy", "mem-heavy", "mixed", "light"][i % 4],
        }
        for i in range(10)
    }
    interference = InterferenceEstimator(cfg).estimate(containers, nodes)
    placer = make_placer(method, cfg)

    res = placer.place(containers, nodes, interference=interference)
    _assert_valid_placement(res.placement, containers, nodes, headroom)
    assert res.solve_time_sec >= 0.0


def test_best_fit_chooses_tighter_node_than_first_fit():
    # Node-0 has 4.0 CPU (3.2 headroom), Node-1 has 2.0 CPU (1.6 headroom).
    # First container (1.0 CPU) fits on Node-0 for First Fit, but fits more tightly on Node-1 for Best Fit.
    nodes = {
        "node-0": {"cpu": 4.0, "mem": 4096.0},
        "node-1": {"cpu": 2.0, "mem": 2048.0},
    }
    containers = {"c0": {"cpu": 1.0, "mem": 512.0}}
    ff = first_fit_place(containers, nodes, headroom_ratio=0.80)
    bf = best_fit_place(containers, nodes, headroom_ratio=0.80)

    assert ff.placement == {"c0": "node-0"}
    assert bf.placement == {"c0": "node-1"}


def test_ilp_no_migration_ignores_previous_placement_while_ilp_full_preserves_it():
    cfg = load_config()
    nodes = build_nodes(cfg, num_nodes=2, node_cpu=4.0, node_mem_mib=4096.0)
    containers = {
        "c0": {"cpu": 1.0, "mem": 1024.0},
        "c1": {"cpu": 1.0, "mem": 1024.0},
    }
    # Start on separate nodes; moving one to consolidate saves w1=10.0
    # vs migration cost w3 * 1.0 = 5.0 (still moves if no interference).
    # Make container memory large (2560 MiB = 2.5 GiB -> migration cost = 5 * 2.5 = 12.5 > w1=10)
    # so ilp_full stays put, while ilp_no_migration consolidates onto 1 node.
    containers = {
        "c0": {"cpu": 1.0, "mem": 1500.0},
        "c1": {"cpu": 1.0, "mem": 1500.0},
    }
    # Use a slightly higher weight on migration to ensure staying put beats consolidation
    cfg["ilp"]["weights"]["w3_migration"] = 8.0  # 8 * (1500/1024) = 11.72 > w1=10
    current = {"c0": "node-0", "c1": "node-1"}

    full = make_placer("ilp_full", cfg).place(containers, nodes, interference={}, current=current)
    no_mig = make_placer("ilp_no_migration", cfg).place(containers, nodes, interference={}, current=current)

    assert full.placement == current
    assert compute_migration_stats(current, full.placement, containers)[0] == 0
    assert len(set(no_mig.placement.values())) == 1
    assert compute_migration_stats(current, no_mig.placement, containers)[0] == 1


def test_first_fit_and_best_fit_zero_migration_when_nothing_changes():
    cfg = load_config()
    nodes = build_nodes(cfg, num_containers=10)
    containers = {f"c{i}": {"cpu": 0.5, "mem": 512.0} for i in range(6)}

    for method in ("first_fit", "best_fit"):
        placer = make_placer(method, cfg)
        p1 = placer.place(containers, nodes).placement
        p2 = placer.place(containers, nodes, current=p1).placement
        assert p1 == p2
        assert compute_migration_stats(p1, p2, containers) == (0, 0.0)


@pytest.mark.parametrize("method", ("first_fit", "best_fit"))
def test_incremental_baselines_only_migrate_overloaded_nodes(method):
    cfg = load_config()
    nodes = {
        "node-0": {"cpu": 4.0, "mem": 4096.0},
        "node-1": {"cpu": 4.0, "mem": 4096.0},
        "node-2": {"cpu": 4.0, "mem": 4096.0},
    }
    placer = make_placer(method, cfg)

    # Current placement spans node-0 and node-1 without overloading either (headroom = 3.2 CPU)
    current = {"c0": "node-0", "c1": "node-0", "c2": "node-1"}
    mild_change = {
        "c0": {"cpu": 1.2, "mem": 256.0},
        "c1": {"cpu": 1.2, "mem": 1024.0},
        "c2": {"cpu": 0.6, "mem": 512.0},
    }
    # Even though c2 would pack onto node-0 from scratch, incremental baseline must NOT move it!
    res_no_overload = placer.place(mild_change, nodes, current=current)
    assert res_no_overload.placement == current
    assert compute_migration_stats(current, res_no_overload.placement, mild_change) == (0, 0.0)

    # Now node-0 overloads (2.0 + 2.0 = 4.0 > 3.2): only c0 (smallest mem on node-0) should move
    overloaded = {
        "c0": {"cpu": 2.0, "mem": 256.0},
        "c1": {"cpu": 2.0, "mem": 1024.0},
        "c2": {"cpu": 0.6, "mem": 512.0},
    }
    res_overload = placer.place(overloaded, nodes, current=current)
    assert res_overload.placement is not None
    assert res_overload.placement["c1"] == "node-0"
    assert res_overload.placement["c2"] == "node-1"
    assert res_overload.placement["c0"] != "node-0"
    assert compute_migration_stats(current, res_overload.placement, overloaded)[0] == 1


def test_greedy_fallback_respects_headroom_interference_and_locks():
    nodes = {"node-0": {"cpu": 4.0, "mem": 4096.0}, "node-1": {"cpu": 4.0, "mem": 4096.0}}
    containers = {
        "c0": {"cpu": 1.0, "mem": 512.0},
        "c1": {"cpu": 1.0, "mem": 512.0},
    }
    # Strong interference outweighs opening a 2nd node -> greedy must separate them
    inter = {("c0", "c1"): 10.0}
    res = greedy_fallback_place(
        containers, nodes, interference=inter, w1_nodes=10.0, w2_interference=2.0, w3_migration=0.0
    )
    assert res.status == "GreedyFallback"
    _assert_valid_placement(res.placement, containers, nodes, headroom=0.80)
    assert res.placement["c0"] != res.placement["c1"]
    assert total_placement_interference(res.placement, inter) == 0.0

    # With both locked on node-0, greedy keeps them locked if headroom permits
    current = {"c0": "node-0", "c1": "node-0"}
    locked = greedy_fallback_place(
        containers, nodes, interference=inter, current=current, locked_containers={"c0", "c1"}
    )
    assert locked.placement == current
    assert locked.locks_relaxed is False

    # Zero-change stability: re-running greedy fallback with current placement moves nothing
    nodes5 = {f"node-{i}": {"cpu": 4.0, "mem": 4096.0} for i in range(5)}
    conts12 = {f"c{i}": {"cpu": 0.6, "mem": 512.0} for i in range(12)}
    p0 = greedy_fallback_place(conts12, nodes5, interference={}, w3_migration=5.0).placement
    p1 = greedy_fallback_place(conts12, nodes5, interference={}, current=p0, w3_migration=5.0).placement
    assert p1 == p0
    assert compute_migration_stats(p0, p1, conts12) == (0, 0.0)


def test_ilp_placer_switches_to_greedy_fallback_above_threshold():
    cfg = copy.deepcopy(load_config())
    cfg["ilp"]["greedy_fallback"]["enabled"] = True
    cfg["ilp"]["greedy_fallback"]["max_ilp_containers"] = 4

    nodes = build_nodes(cfg, num_nodes=3, node_cpu=4.0, node_mem_mib=4096.0)
    containers = {f"c{i}": {"cpu": 0.5, "mem": 512.0, "profile": "mixed"} for i in range(6)}
    inter = InterferenceEstimator(cfg).estimate(containers, nodes)

    placer = make_placer("ilp_full", cfg)
    res = placer.place(containers, nodes, interference=inter)
    assert res.status == "GreedyFallback"
    _assert_valid_placement(res.placement, containers, nodes, headroom=cfg["cluster"]["headroom_ratio"])
    assert res.solve_time_sec < 0.2

