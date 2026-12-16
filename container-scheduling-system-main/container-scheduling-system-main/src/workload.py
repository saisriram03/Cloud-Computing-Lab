"""Seeded synthetic workload generator with drifting CPU and memory demands."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

import numpy as np


def generate_workload(
    num_containers: int,
    num_steps: int,
    config: Mapping[str, Any],
    seed: int = 42,
    drift_std: float | None = None,
    burst_prob: float | None = None,
    burst_scale: float | None = None,
) -> List[Dict[str, Dict[str, Any]]]:
    """Generate a reproducible time series of container CPU and memory demands.

    Returns a list of `num_steps` snapshots. Each snapshot maps:
        container_id -> {"cpu": float (cores), "mem": float (MiB), "profile": str}

    Demands evolve via mild mean-reverting Gaussian drift plus occasional random
    bursts/drops, clamped within each profile's configured [min, max] bounds.
    """
    if num_containers < 1:
        raise ValueError("num_containers must be >= 1.")
    if num_steps < 1:
        raise ValueError("num_steps must be >= 1.")

    wl_cfg = config["workload"]
    profiles: Mapping[str, Mapping[str, float]] = wl_cfg["profiles"]
    profile_names = list(profiles.keys())

    eff_drift = float(wl_cfg.get("drift_std", 0.06) if drift_std is None else drift_std)
    eff_burst_prob = float(wl_cfg.get("burst_prob", 0.04) if burst_prob is None else burst_prob)
    eff_burst_scale = float(wl_cfg.get("burst_scale", 0.35) if burst_scale is None else burst_scale)

    rng = np.random.default_rng(seed)

    # Balanced assignment of profiles across containers, shuffled reproducibly
    assigned_profiles = [profile_names[i % len(profile_names)] for i in range(num_containers)]
    rng.shuffle(assigned_profiles)

    # Initialize step 0 near each profile's baseline demand
    current_state: Dict[str, Dict[str, Any]] = {}
    for i, pname in enumerate(assigned_profiles):
        spec = profiles[pname]
        cid = f"c{i}"
        init_cpu = float(spec["base_cpu"]) * (1.0 + rng.uniform(-0.10, 0.10))
        init_mem = float(spec["base_mem_mib"]) * (1.0 + rng.uniform(-0.10, 0.10))
        current_state[cid] = {
            "cpu": round(float(np.clip(init_cpu, spec["min_cpu"], spec["max_cpu"])), 3),
            "mem": round(float(np.clip(init_mem, spec["min_mem_mib"], spec["max_mem_mib"])), 1),
            "profile": pname,
        }

    trace: List[Dict[str, Dict[str, Any]]] = [
        {cid: dict(val) for cid, val in current_state.items()}
    ]

    # Evolve demands over steps 1 .. num_steps - 1
    mean_reversion = 0.08
    for _ in range(1, num_steps):
        next_state: Dict[str, Dict[str, Any]] = {}
        for cid, prev in current_state.items():
            pname = prev["profile"]
            spec = profiles[pname]

            if eff_drift == 0.0 and eff_burst_prob == 0.0:
                next_state[cid] = dict(prev)
                continue

            cpu = prev["cpu"]
            mem = prev["mem"]

            # Gentle pull toward profile baseline + relative Gaussian drift
            cpu += mean_reversion * (float(spec["base_cpu"]) - cpu)
            mem += mean_reversion * (float(spec["base_mem_mib"]) - mem)

            if eff_drift > 0.0:
                cpu *= 1.0 + float(rng.normal(0.0, eff_drift))
                mem *= 1.0 + float(rng.normal(0.0, eff_drift))

            # Occasional sudden load burst or drop
            if eff_burst_prob > 0.0 and rng.random() < eff_burst_prob:
                direction = 1.0 if rng.random() < 0.5 else -1.0
                cpu *= 1.0 + direction * eff_burst_scale
            if eff_burst_prob > 0.0 and rng.random() < eff_burst_prob:
                direction = 1.0 if rng.random() < 0.5 else -1.0
                mem *= 1.0 + direction * eff_burst_scale

            next_state[cid] = {
                "cpu": round(float(np.clip(cpu, spec["min_cpu"], spec["max_cpu"])), 3),
                "mem": round(float(np.clip(mem, spec["min_mem_mib"], spec["max_mem_mib"])), 1),
                "profile": pname,
            }

        current_state = next_state
        trace.append({cid: dict(val) for cid, val in current_state.items()})

    return trace
