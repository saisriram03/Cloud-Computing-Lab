"""Live Kubernetes placement control loop (Phase 4).

Executes the closed-loop workflow on a real Kubernetes (`kind`) cluster:
    monitor (metrics-server) -> detect demand change -> estimate interference
    -> solve placement (ILP or baseline) -> apply hysteresis & patch nodeSelector
    -> wait for pod rollout -> record StepMetric CSV.
"""

from __future__ import annotations

import copy
import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from src.baselines import Placer, make_placer
from src.config import build_nodes, load_config
from src.interference import InterferenceEstimator
from src.k8s_adapter import K8sAdapter
from src.metrics import StepMetric, evaluate_step, save_metrics_csv
from src.simulator import demand_exceeds_threshold

logger = logging.getLogger(__name__)


class PlacementController:
    """Dynamic placement controller operating against a real Kubernetes cluster."""

    def __init__(
        self,
        adapter: K8sAdapter,
        placer: Placer,
        config: Optional[Mapping[str, Any]] = None,
        nodes: Optional[Mapping[str, Mapping[str, float]]] = None,
        seed: int = 42,
    ):
        self.adapter = adapter
        self.placer = placer
        self.cfg = config if config is not None else load_config()
        self.nodes = (
            {m: dict(s) for m, s in nodes.items()}
            if nodes is not None
            else build_nodes(self.cfg, use_kind_nodes=True)
        )
        self.seed = int(seed)
        self.estimator = InterferenceEstimator(self.cfg)
        self.headroom_ratio = float(self.cfg["cluster"]["headroom_ratio"])
        self.mem_unit_mib = float(self.cfg["ilp"].get("migration_mem_unit_mib", 1024.0))
        self.change_threshold = float(self.cfg["simulation"]["change_threshold"])
        self.hysteresis_steps = int(self.cfg["simulation"]["hysteresis_steps"])

        self.current_placement: Optional[Dict[str, str]] = None
        self.last_opt_demands: Optional[Dict[str, Dict[str, Any]]] = None
        self.last_migrated_step: Dict[str, int] = {}
        self.metrics: List[StepMetric] = []

    def step(
        self,
        step_idx: int,
        fallback_demands: Optional[Mapping[str, Mapping[str, Any]]] = None,
        wait_for_rollout: bool = True,
        rollout_timeout_sec: float = 90.0,
    ) -> Tuple[StepMetric, List[str]]:
        """Run one control-loop iteration and return `(StepMetric, migrated_workloads)`."""
        # 1. Monitor live usage from Kubernetes metrics-server
        demands, measured_count = self.adapter.get_live_usage(fallback_demands=fallback_demands)
        if not demands:
            raise RuntimeError("No workload pods or demands available to schedule.")

        # Sync current placement from cluster on step 0 if not yet tracked
        if self.current_placement is None:
            observed = self.adapter.get_current_placement()
            if observed and set(observed.keys()) >= set(demands.keys()):
                self.current_placement = {k: observed[k] for k in demands}

        # 2. Estimate pairwise interference (proxy or measured JSON matrix)
        pairwise = self.estimator.estimate(demands, self.nodes)

        # 3. Detect demand change above threshold
        if step_idx == 0 or self.last_opt_demands is None:
            triggered = True
        else:
            triggered = demand_exceeds_threshold(demands, self.last_opt_demands, self.change_threshold)

        old_placement = dict(self.current_placement) if self.current_placement is not None else None
        migrated: List[str] = []

        if triggered:
            locked: Set[str] = set()
            if (
                self.current_placement is not None
                and self.placer.uses_hysteresis
                and self.hysteresis_steps > 0
            ):
                locked = {
                    cid
                    for cid, prev_step in self.last_migrated_step.items()
                    if (step_idx - prev_step) < self.hysteresis_steps
                }

            # 4. Solve placement (ILP or baseline)
            result = self.placer.place(
                containers=demands,
                nodes=self.nodes,
                interference=pairwise,
                current=self.current_placement,
                locked_containers=locked,
            )
            solve_time = result.solve_time_sec
            status = result.status

            # 5. Apply placement via Kubernetes Deployment nodeSelector patch
            if result.placement is not None:
                target = result.placement
                migrated = self.adapter.apply_placement(
                    target_placement=target,
                    current_placement=self.current_placement,
                )
                if migrated and wait_for_rollout:
                    self.adapter.wait_for_placement_ready(target, timeout_sec=rollout_timeout_sec)

                for cid in migrated:
                    self.last_migrated_step[cid] = step_idx

                self.current_placement = dict(target)
                self.last_opt_demands = copy.deepcopy(dict(demands))
            elif self.current_placement is None:
                raise RuntimeError(
                    f"Initial cluster placement failed for {self.placer.name} (status={status})."
                )
        else:
            solve_time = 0.0
            status = "Skipped"

        assert self.current_placement is not None
        logger.info(
            "Step %d [%s]: measured=%d/%d triggered=%s migrated=%d status=%s solve=%.4fs",
            step_idx,
            self.placer.name,
            measured_count,
            len(demands),
            triggered,
            len(migrated),
            status,
            solve_time,
        )

        # 6. Record StepMetric using the exact same CSV schema as simulator.py
        metric = evaluate_step(
            step=step_idx,
            method=self.placer.name,
            seed=self.seed,
            placement=self.current_placement,
            old_placement=old_placement,
            containers=demands,
            nodes=self.nodes,
            pairwise_interference=pairwise,
            headroom_ratio=self.headroom_ratio,
            mem_unit_mib=self.mem_unit_mib,
            reoptimized=triggered,
            solve_time_sec=solve_time,
            status=status,
        )
        self.metrics.append(metric)
        return metric, migrated

    def run_scenario(
        self,
        demand_schedule: Sequence[Mapping[str, Mapping[str, Any]]],
        settle_seconds: float = 16.0,
        csv_path: Optional[str | Path] = None,
        on_step: Optional[Callable[[int, StepMetric, List[str]], None]] = None,
    ) -> List[StepMetric]:
        """Run a multi-step dynamic scenario against the live Kubernetes cluster."""
        for step_idx, step_demands in enumerate(demand_schedule):
            if step_idx > 0:
                self.adapter.push_live_targets(step_demands)
                if settle_seconds > 0:
                    time.sleep(settle_seconds)

            metric, migrated = self.step(step_idx=step_idx, fallback_demands=step_demands)
            if on_step is not None:
                on_step(step_idx, metric, migrated)

        if csv_path is not None:
            save_metrics_csv(self.metrics, csv_path)
        return list(self.metrics)


def make_controller(
    method_name: str,
    adapter: K8sAdapter,
    config: Optional[Mapping[str, Any]] = None,
    seed: int = 42,
) -> PlacementController:
    """Convenience factory to create a `PlacementController` for any named method."""
    cfg = config if config is not None else load_config()
    placer = make_placer(method_name, cfg)
    return PlacementController(adapter=adapter, placer=placer, config=cfg, seed=seed)
