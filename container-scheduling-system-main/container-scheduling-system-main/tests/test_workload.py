"""Unit tests for the seeded synthetic workload generator."""

from src.config import load_config
from src.workload import generate_workload


def test_workload_reproducible_with_same_seed():
    cfg = load_config()
    trace1 = generate_workload(num_containers=10, num_steps=20, config=cfg, seed=123)
    trace2 = generate_workload(num_containers=10, num_steps=20, config=cfg, seed=123)
    trace3 = generate_workload(num_containers=10, num_steps=20, config=cfg, seed=999)

    assert len(trace1) == 20
    assert trace1 == trace2
    assert trace1 != trace3


def test_workload_stays_within_profile_bounds():
    cfg = load_config()
    profiles = cfg["workload"]["profiles"]
    trace = generate_workload(num_containers=12, num_steps=100, config=cfg, seed=7)

    for snap in trace:
        assert len(snap) == 12
        for spec in snap.values():
            p = profiles[spec["profile"]]
            assert p["min_cpu"] <= spec["cpu"] <= p["max_cpu"]
            assert p["min_mem_mib"] <= spec["mem"] <= p["max_mem_mib"]


def test_zero_drift_workload_is_constant():
    cfg = load_config()
    trace = generate_workload(
        num_containers=6,
        num_steps=15,
        config=cfg,
        seed=1,
        drift_std=0.0,
        burst_prob=0.0,
    )
    for snap in trace[1:]:
        assert snap == trace[0]
