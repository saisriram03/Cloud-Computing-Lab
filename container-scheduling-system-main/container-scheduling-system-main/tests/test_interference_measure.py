"""Unit tests for Phase 3 stress-ng output parsing and slowdown calculation."""

import pytest

from experiments.measure_interference import (
    compute_slowdown,
    parse_stress_ng_metrics,
    plot_interference_heatmap,
)


SAMPLE_STRESS_NG_OUTPUT = """
stress-ng: info:  [1] setting to a 6 secs run per stressor
stress-ng: info:  [1] dispatching hogs: 1 cpu, 1 vm
stress-ng: metrc: [1] stressor       bogo ops real time  usr time  sys time   bogo ops/s     bogo ops/s
stress-ng: metrc: [1]                           (secs)    (secs)    (secs)   (real time) (usr+sys time)
stress-ng: metrc: [1] cpu                4200      6.01      5.99      0.01       698.84         700.00
stress-ng: metrc: [1] vm                98000      6.02      4.20      1.80     16279.07       16333.33
stress-ng: info:  [1] skipped: 0
stress-ng: info:  [1] passed: 2: cpu (1) vm (1)
"""


def test_parse_stress_ng_metrics_extracts_both_stressors():
    parsed = parse_stress_ng_metrics(SAMPLE_STRESS_NG_OUTPUT)
    assert parsed == {"cpu": pytest.approx(698.84), "vm": pytest.approx(16279.07)}


def test_compute_slowdown_clamps_negative_and_averages_stressors():
    baseline = {"cpu": 1000.0, "vm": 20000.0}
    # 40% slowdown on cpu, 20% slowdown on vm -> mean 30%
    colocated = {"cpu": 600.0, "vm": 16000.0}
    assert compute_slowdown(baseline, colocated) == pytest.approx(0.30)

    # Slightly faster than baseline (noise) clamps to 0.0
    faster = {"cpu": 1050.0, "vm": 21000.0}
    assert compute_slowdown(baseline, faster) == 0.0


def test_plot_interference_heatmap_creates_png(tmp_path):
    stats = {
        "cpu-heavy|cpu-heavy": {"penalty_mean": 0.95, "penalty_std": 0.04},
        "cpu-heavy|light": {"penalty_mean": 0.12, "penalty_std": 0.02},
    }
    out = plot_interference_heatmap(stats, tmp_path / "heatmap.png")
    assert out.exists() and out.stat().st_size > 1000
