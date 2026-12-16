"""Tests for config loading and per-scale cluster sizing."""

from src.config import build_nodes, load_config


def test_load_default_config():
    cfg = load_config()
    assert cfg["cluster"]["headroom_ratio"] == 0.80
    assert cfg["simulation"]["num_steps"] == 100
    assert cfg["interference"]["source"] in ("proxy", "matrix")


def test_build_kind_nodes():
    cfg = load_config()
    nodes = build_nodes(cfg, use_kind_nodes=True)
    assert len(nodes) == 3
    for spec in nodes.values():
        assert spec["cpu"] == 4.0
        assert spec["mem"] == 4096.0


def test_build_nodes_per_scale_and_autoscale():
    cfg = load_config()
    assert len(build_nodes(cfg, num_containers=10)) == 3
    assert len(build_nodes(cfg, num_containers=25)) == 8
    assert len(build_nodes(cfg, num_containers=50)) == 15

    # Unlisted scale uses auto_scale rule: ceil(35 / 3.5) = 10
    nodes_35 = build_nodes(cfg, num_containers=35)
    assert len(nodes_35) == 10

    # Explicit override takes precedence
    custom = build_nodes(cfg, num_nodes=5, node_cpu=8.0, node_mem_mib=8192.0)
    assert len(custom) == 5
    assert custom["node-0"] == {"cpu": 8.0, "mem": 8192.0}
