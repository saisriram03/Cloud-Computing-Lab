"""Unit tests for pairwise interference estimation (matrix and proxy modes)."""

import copy

from src.config import build_nodes, load_config
from src.interference import (
    InterferenceEstimator,
    compute_proxy_interference,
    total_placement_interference,
)


def test_proxy_interference_grows_with_combined_usage():
    nodes = {"node-0": {"cpu": 4.0, "mem": 4096.0}}
    containers = {
        "light-1": {"cpu": 0.2, "mem": 256.0, "profile": "light"},
        "light-2": {"cpu": 0.2, "mem": 256.0, "profile": "light"},
        "heavy-1": {"cpu": 1.2, "mem": 512.0, "profile": "cpu-heavy"},
        "heavy-2": {"cpu": 1.2, "mem": 512.0, "profile": "cpu-heavy"},
    }
    penalties = compute_proxy_interference(containers, nodes, threshold_ratio=0.30, max_penalty=3.0)
    assert penalties[("light-1", "light-2")] == 0.0
    assert penalties[("heavy-1", "heavy-2")] > penalties[("light-1", "heavy-1")]
    assert penalties[("heavy-1", "heavy-2")] > 0.0


def test_matrix_mode_loads_and_matches_profiles():
    cfg = copy.deepcopy(load_config())
    cfg["interference"]["source"] = "matrix"
    cfg["interference"]["matrix_path"] = "data/sample_interference.json"
    estimator = InterferenceEstimator(cfg)
    nodes = build_nodes(cfg, num_containers=10)

    containers = {
        "c0": {"cpu": 0.8, "mem": 320.0, "profile": "cpu-heavy"},
        "c1": {"cpu": 0.8, "mem": 320.0, "profile": "cpu-heavy"},
        "c2": {"cpu": 0.25, "mem": 256.0, "profile": "light"},
    }
    penalties = estimator.estimate(containers, nodes)
    assert penalties[("c0", "c1")] == 2.5
    assert penalties[("c0", "c2")] == 0.2
    assert penalties[("c1", "c2")] == 0.2


def test_measured_interference_json_loads_in_matrix_mode():
    cfg = copy.deepcopy(load_config())
    cfg["interference"]["source"] = "matrix"
    cfg["interference"]["matrix_path"] = "data/measured_interference.json"
    estimator = InterferenceEstimator(cfg)
    nodes = build_nodes(cfg, num_containers=10)

    containers = {
        "c0": {"cpu": 0.8, "mem": 320.0, "profile": "mem-heavy"},
        "c1": {"cpu": 0.8, "mem": 320.0, "profile": "mem-heavy"},
        "c2": {"cpu": 0.25, "mem": 256.0, "profile": "light"},
    }
    penalties = estimator.estimate(containers, nodes)
    assert penalties[("c0", "c1")] > penalties[("c0", "c2")] > 0.0


def test_total_placement_interference_counts_only_colocated_pairs():
    penalties = {("c0", "c1"): 2.5, ("c0", "c2"): 0.5, ("c1", "c2"): 1.0}
    same_node = {"c0": "node-0", "c1": "node-0", "c2": "node-1"}
    split_nodes = {"c0": "node-0", "c1": "node-1", "c2": "node-2"}

    assert total_placement_interference(same_node, penalties) == 2.5
    assert total_placement_interference(split_nodes, penalties) == 0.0
