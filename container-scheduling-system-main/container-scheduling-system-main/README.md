# Dynamic, Interference-Aware & Migration-Aware Container Placement (ILP on Kubernetes)

A reproducible student research prototype that dynamically places stateless containers across Kubernetes worker nodes using **Integer Linear Programming (ILP)** with **PuLP (`2.9.0`)**, evaluated both in a **20-seed multi-scale simulator** and live on a **3-worker `kind` Kubernetes cluster** with real `metrics-server` monitoring and real `nodeSelector` pod migrations.

The placement engine balances three competing goals:
1. **Node consolidation (`w1`)** — use fewer active worker nodes.
2. **Pairwise interference reduction (`w2`)** — separate co-located containers that degrade each other's performance (using either a dynamic resource-pressure **proxy** or a **measured pairwise slowdown matrix** from Docker `stress-ng` benchmarks).
3. **Migration awareness (`w3`)** — move a container only when the placement gain outweighs a **memory-proportional migration cost**, guarded by a **demand-change trigger** and per-container **hysteresis** to prevent thrashing.

---

## System Architecture & Workflow

```mermaid
flowchart LR
    M["1. Monitor<br/>(Simulator or k8s metrics-server)"] --> D{"2. Any container demand<br/>change &gt; threshold?"}
    D -- "No" --> S["Skip re-optimization<br/>(0 migrations)"]
    D -- "Yes" --> I["3. Estimate Pairwise<br/>Interference<br/>(Proxy or Measured JSON)"]
    I --> O["4. Solve Placement<br/>(ILP via PuLP/CBC<br/>or Greedy Fallback)"]
    O --> H["5. Hysteresis Check<br/>&amp; Migration Diff"]
    H --> A["6. Apply Placement<br/>(Patch Deployment nodeSelector)"]
    A --> L["7. Record Unified StepMetric CSV"]
```

### How Each Component Works (Viva Quick Reference)

| Component | File | Purpose |
|---|---|---|
| **Config & Scaling** | `config.yaml`, `src/config.py` | Stores logical node capacities (`3 × 4 CPU / 4096 MiB` for `kind`), `80%` headroom limit, ILP weights (`w1=10, w2=2, w3=5`), thresholds (`change_threshold=0.15`, `hysteresis_steps=5`), interference source (`proxy`/`matrix`), and per-scale/auto-scale cluster sizing for 10, 25, 50+ containers. |
| **Interference Model** | `src/interference.py` | Switchable pairwise penalty estimator: **`matrix`** loads symmetric penalties from JSON (`data/measured_interference.json`), while **`proxy`** increases pairwise penalty linearly once two containers' combined CPU or memory usage exceeds 30% of node capacity. |
| **ILP Model** | `src/model.py` | Builds and solves the PuLP `2.9.0` CBC model with binary variables `x[c][m]`, `used[m]`, linearized co-location `same[i][m] >= x[a][m] + x[b][m] - 1`, memory-proportional migration `moved[c] * (mem_mib / 1024)`, hysteresis locks (with automatic overload relaxation), wall-clock time limit, and honest `Optimal` / `TimeLimitFeasible` / `TimeLimitNoSolution` reporting. |
| **Baselines & Fallback** | `src/baselines.py` | Implements **First Fit**, **Best Fit**, **ILP without interference** (`w2=0`), **ILP without migration** (`w3=0`, no hysteresis), **Full ILP**, and an incremental objective-aware **Greedy Fallback** when problem scale exceeds practical CBC limits (`N > 25`) or CBC times out without a feasible solution. |
| **Workload & Simulator** | `src/workload.py`, `src/simulator.py` | Seeded mean-reverting drifting workload generator across 4 profiles (`cpu-heavy`, `mem-heavy`, `mixed`, `light`) and a 100-step time loop enforcing threshold triggers and per-container hysteresis. |
| **Unified Metrics** | `src/metrics.py` | Shared `StepMetric` CSV schema used identically by both Phase 2 simulated experiments and Phase 4 real Kubernetes runs (`nodes_used`, `total_interference`, `migration_count`, `migration_cost`, `overloaded_nodes`, `over_headroom_nodes`, `reoptimized`, `solve_time_sec`, `status`). |
| **Live Kubernetes Layer** | `src/k8s_adapter.py`, `src/controller.py` | Uses the official `kubernetes` Python client to deploy stateless workload Deployments (`replicas=1`, explicit requests/limits), query live usage from `metrics.k8s.io/v1beta1`, patch `spec.template.spec.nodeSelector["kubernetes.io/hostname"]` to migrate pods, and drive live load changes via `/tmp/target_load.json` without spurious pod restarts. |

### Mathematical ILP Formulation (`src/model.py`)

Given containers $C$, worker nodes $N$, logical capacities $(\text{CPU}_m, \text{MEM}_m)$, headroom $\alpha = 0.80$, pairwise penalties $P_{a,b} \ge 0$, and previous placement $\text{prev}(c)$:

- **Decision variables**:
  - $x_{c,m} \in \{0,1\}$: container $c$ assigned to node $m$.
  - $y_m \in \{0,1\}$: node $m$ active.
  - $s_{(a,b),m} \in \{0,1\}$: both $a$ and $b$ co-located on node $m$ (created only for pairs with $P_{a,b} > 0$).
  - $z_c \in \{0,1\}$: container $c$ moved from $\text{prev}(c)$.

- **Objective**:
$$\min \; w_1 \sum_{m \in N} y_m + w_2 \sum_{(a,b)} \sum_{m \in N} P_{a,b}\, s_{(a,b),m} + w_3 \sum_{c \in C} \frac{\text{mem}_c}{1024}\, z_c$$

- **Constraints**:
  1. **Exact assignment**: $\sum_{m \in N} x_{c,m} = 1 \quad \forall c \in C$.
  2. **Logical capacity with 80% headroom**:
     $$\sum_{c \in C} \text{cpu}_c\, x_{c,m} \le \alpha \cdot \text{CPU}_m \cdot y_m, \qquad \sum_{c \in C} \text{mem}_c\, x_{c,m} \le \alpha \cdot \text{MEM}_m \cdot y_m \quad \forall m \in N.$$
  3. **Linearized pairwise interference**: $s_{(a,b),m} \ge x_{a,m} + x_{b,m} - 1 \quad \forall (a,b), m$.
  4. **Migration indicator**: $z_c \ge 1 - x_{c,\text{prev}(c)} \quad \forall c \in C$.
  5. **Hysteresis lock**: $x_{c,\text{prev}(c)} = 1$ if $t - t^{\text{last\_mig}}_c < H$ (relaxed automatically only if keeping locked containers pinned makes node headroom infeasible).

---

## Repository Structure

```text
container-scheduling-system/
├── config.yaml                  # node capacities, cluster scaling, ILP weights, thresholds, interference source
├── requirements.txt             # pinned dependencies (pulp==2.9.0, PyYAML, numpy, matplotlib, kubernetes, pytest)
├── docker/
│   ├── Dockerfile               # alpine:3.20 + stress-ng + python3 workload image (placement-workload:v1)
│   └── workload_runner.py       # dynamic CPU/memory load runner with live /tmp/target_load.json updates
├── k8s/
│   ├── kind-config.yaml         # 1 control-plane + 3 worker nodes
│   ├── metrics-server-patch.json # --kubelet-insecure-tls + --metric-resolution=15s
│   ├── setup_cluster.ps1        # Windows cluster setup script (builds image, creates kind, installs metrics-server)
│   ├── setup_cluster.sh         # Linux/WSL2 equivalent setup script
│   └── teardown_cluster.ps1     # delete kind cluster
├── data/
│   ├── sample_interference.json   # synthetic fixture for matrix-mode unit tests
│   └── measured_interference.json # Phase 3 real pairwise slowdown matrix (Docker + stress-ng)
├── src/
│   ├── config.py
│   ├── interference.py
│   ├── model.py
│   ├── baselines.py
│   ├── workload.py
│   ├── metrics.py
│   ├── simulator.py
│   ├── k8s_adapter.py
│   └── controller.py
├── experiments/
│   ├── run_sim.py               # Phase 2: 20-seed multi-scale simulation + raw ILP scalability probe
│   ├── measure_interference.py  # Phase 3: Docker stress-ng solo + pair slowdown benchmark
│   ├── run_k8s.py               # Phase 4: live kind-cluster comparison
│   └── plot_results.py          # matplotlib plotting (shared across sim and k8s CSVs)
├── tests/                       # 43 automated unit & integration tests (pytest)
└── results/
    ├── sim/                     # Phase 2 CSVs + run_metadata.json
    ├── interference/            # Phase 3 raw & summary CSVs
    ├── k8s/                     # Phase 4 per-step CSVs, k8s_summary.csv, k8s_metadata.json
    └── plots/                   # All generated PNG figures
```

---

## Setup & Full Reproduction Guide

### 1. Prerequisites
- **OS**: Windows 11 with **WSL2** + **Docker Desktop** (or Linux with Docker).
- **Tools**: Python `3.10+` (tested on `3.12.10`), `docker`, `kind`, `kubectl`.

### 2. Install Pinned Python Environment & Run Tests
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -v
```

### 3. Reproduce Phase 2 (20-Seed Simulated Experiments + Plots)
```powershell
.\.venv\Scripts\python.exe -m experiments.run_sim --scales 10 25 50 --seeds 20 --steps 100 --time-limit 2 --max-ilp-containers 25 --out-dir results/sim --scalability-time-limit 10
.\.venv\Scripts\python.exe -m experiments.plot_results --sim-dir results/sim --out-dir results/plots
```

### 4. Reproduce Phase 3 (Real Docker Pairwise Interference Matrix)
*(Requires Docker Desktop running.)*
```powershell
.\.venv\Scripts\python.exe -m experiments.measure_interference --repeats 3 --duration 6 --cpuset 0-1
```

### 5. Reproduce Phase 4 (Real 3-Worker `kind` Kubernetes Cluster Experiment)
*(Requires Docker Desktop running.)*
```powershell
# Create 1 control-plane + 3 workers, load placement-workload:v1, install metrics-server (--kubelet-insecure-tls)
.\k8s\setup_cluster.ps1

# Run all 5 methods on the live cluster using the Phase 3 measured interference matrix
.\.venv\Scripts\python.exe -m experiments.run_k8s --steps 10 --containers 10 --seed 42 --settle-seconds 16 --interference matrix --out-dir results/k8s --plots-dir results/plots

# Optional cleanup when finished
.\k8s\teardown_cluster.ps1
```

---

## Phase 2 Results: Simulated Multi-Seed Experiments

All numbers come from a real run logged in `results/sim/run_metadata.json` (`results/sim/sim_runs.csv`, `results/sim/sim_summary.csv`):
- **Seeds**: `0..19` (20 seeds per scale), **Steps**: `100` per run.
- **Config**: `headroom_ratio=0.80`, `w1=10`, `w2=2`, `w3=5`, `change_threshold=0.15`, `hysteresis_steps=5`, `interference=proxy`, per-solve ILP `time_limit=2s`, greedy fallback at `N > 25` or on timeout without incumbent.
- **Cluster scaling**: `10 pods -> 3 nodes`, `25 pods -> 8 nodes`, `50 pods -> 15 nodes` (each node `4.0` CPU, `4096` MiB).

| Scale (Nodes) | Method | Active Nodes | Mean Interference | Total Migrations | Migration Cost (GiB) | Overloaded | Mean Solve Time (s) | TimeLimit % | Fallback % |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **10** (3) | First Fit | 2.04 ± 0.08 | 2.07 ± 0.45 | 49.7 ± 18.9 | 21.86 ± 10.84 | 0.0 | 0.000 ± 0.000 | 0% | 0% |
| **10** (3) | Best Fit | 2.04 ± 0.08 | 2.07 ± 0.45 | 49.5 ± 18.4 | 21.83 ± 10.72 | 0.0 | 0.000 ± 0.000 | 0% | 0% |
| **10** (3) | ILP (no interf.) | 2.00 ± 0.02 | 2.04 ± 0.38 | 3.1 ± 2.9 | 0.94 ± 1.20 | 0.0 | 0.051 ± 0.004 | 0% | 0% |
| **10** (3) | ILP (no mig.) | 2.00 ± 0.00 | 1.47 ± 0.33 | 475.3 ± 26.3 | 219.32 ± 14.33 | 0.0 | 0.901 ± 0.136 | 1% | 0% |
| **10** (3) | **ILP (full)** | **2.01 ± 0.02** | **1.93 ± 0.38** | **3.6 ± 3.2** | **1.07 ± 1.02** | **0.0** | **0.094 ± 0.016** | **0%** | **0%** |
| **25** (8) | First Fit | 4.90 ± 0.10 | 5.61 ± 0.61 | 361.8 ± 51.6 | 154.58 ± 30.02 | 0.0 | 0.000 ± 0.000 | 0% | 0% |
| **25** (8) | Best Fit | 4.90 ± 0.10 | 5.61 ± 0.61 | 358.7 ± 49.0 | 154.14 ± 29.37 | 0.0 | 0.000 ± 0.000 | 0% | 0% |
| **25** (8) | ILP (no interf.) | 4.66 ± 0.21 | 5.26 ± 0.50 | 82.6 ± 29.5 | 25.81 ± 9.61 | 0.0 | 0.301 ± 0.246 | 1% | 0% |
| **25** (8) | ILP (no mig.) | 6.58 ± 0.17 | 2.81 ± 0.62 | 1977.3 ± 71.9 | 881.46 ± 36.57 | 0.0 | 2.576 ± 0.476 | 100% | 19% |
| **25** (8) | **ILP (full)** | **4.98 ± 0.14** | **4.40 ± 0.53** | **53.5 ± 19.9** | **17.13 ± 6.33** | **0.0** | **1.090 ± 0.407** | **21%** | **0%** |
| **50** (15) | First Fit | 8.99 ± 0.10 | 11.46 ± 0.83 | 1046.5 ± 66.9 | 432.30 ± 36.85 | 0.0 | 0.000 ± 0.000 | 0% | 0% |
| **50** (15) | Best Fit | 8.99 ± 0.10 | 11.46 ± 0.84 | 1036.2 ± 64.5 | 429.40 ± 33.65 | 0.0 | 0.000 ± 0.000 | 0% | 0% |
| **50** (15) | ILP (no interf.) | 9.87 ± 0.19 | 10.34 ± 0.80 | 46.4 ± 6.3 | 13.00 ± 1.73 | 0.0 | 0.000 ± 0.000 | 0% | 100% |
| **50** (15) | ILP (no mig.) | 8.84 ± 0.11 | 12.07 ± 0.67 | 2711.2 ± 61.3 | 1252.12 ± 34.21 | 0.0 | 0.001 ± 0.000 | 0% | 100% |
| **50** (15) | **ILP (full, fallback)** | **10.04 ± 0.41** | **9.56 ± 0.72** | **51.9 ± 10.7** | **13.89 ± 2.92** | **0.0** | **0.001 ± 0.000** | **0%** | **100%** |

![Phase 2 Summary Dashboard](results/plots/summary_dashboard.png)

### Where Exact ILP Stops Being Practical (Raw CBC Scalability, No Fallback, 10s Cap)

Measured across 5 seeds (`0..4`) in `results/sim/ilp_scalability.csv`:

| Containers | Nodes | Nonzero Pairs | Cold-start `init` (s) | `init` TimeLimit % | Warm `reopt` (s) | `reopt` TimeLimit % |
|---:|---:|---:|---:|---:|---:|---:|
| 10 | 3 | 21 | 0.927 ± 0.299 | 0% | 0.064 ± 0.020 | 0% |
| 15 | 5 | 48 | 10.086 ± 0.008 | 100% | 0.130 ± 0.026 | 0% |
| 20 | 6 | 79 | 10.085 ± 0.011 | 100% | 0.732 ± 0.647 | 0% |
| 25 | 8 | 121 | 10.143 ± 0.009 | 100% | 3.482 ± 4.138 | 20% |
| 35 | 10 | 260 | 10.235 ± 0.089 | 100% | 9.010 ± 2.818 | 80% |
| 50 | 15 | 497 | 10.568 ± 0.231 | 100% | 10.507 ± 0.144 | 100% |

![Solve Time & Raw ILP Scalability](results/plots/solve_time_vs_scale.png)

- **Practicality boundary**: Because pairwise linearization adds $O(N^2 \cdot M)$ binary variables (`same[i][m]`), cold-start ILP hits the 10s cap at **15 containers** (node permutation symmetry), while warm migration-aware re-optimization stays practical up to **20–25 containers** (`0.73s` at 20, `3.48s` with 20% timeouts at 25) and becomes impractical at **35–50 containers** (80–100% timeouts).
- Activating the incremental greedy fallback above 25 containers keeps solve time at `~1 ms` at 50 containers while still cutting interference by `16.6%` (`9.56` vs `11.46`) and migration cost by `31×` (`13.89` vs `432.30` GiB) compared to First Fit / Best Fit.

![Interference vs Scale](results/plots/interference_vs_scale.png)
![Migrations vs Scale](results/plots/migrations_vs_scale.png)
![Nodes Used vs Scale](results/plots/nodes_used_vs_scale.png)
![Representative 100-Step Trajectory](results/plots/step_traces_sim.png)

---

## Phase 3 Results: Real Interference Measurements (Docker + `stress-ng`)

Measured via `experiments/measure_interference.py` (`--repeats 3 --duration 6 --cpuset 0-1`, image `placement-workload:v1` with `stress-ng 0.17.08`). Containers were pinned to the same 2-core slice (`--cpuset-cpus=0-1`) so co-located pairs genuinely contend on shared cores/cache/memory. Full data in `data/measured_interference.json` and `results/interference/`.

### Solo Baselines (3 repeats each)

| Profile | Stressor | Mean Throughput (bogo ops/s) | Std Dev | CV |
|---|---|---:|---:|---:|
| `cpu-heavy` | `cpu` (2× matrixprod) | 1693.92 | 129.44 | 7.6% |
| `mem-heavy` | `vm` (2× 256M write64) | 1697.27 | 78.13 | 4.6% |
| `mixed` | `cpu` (1×) / `vm` (1× 128M) | 888.41 / 864.28 | 7.70 / 11.99 | 0.9% / 1.4% |
| `light` | `cpu` (1× 25% load) | 188.74 | 4.22 | 2.2% |

### Pairwise Co-location Slowdown Matrix (3 repeats per pair)

| Pair (`A \| B`) | Slowdown A (mean ± std) | Slowdown B (mean ± std) | Combined Penalty (`A + B`) |
|---|---:|---:|---:|
| `mem-heavy \| mem-heavy` | 0.530 ± 0.069 | 0.565 ± 0.055 | **1.095 ± 0.124** |
| `mem-heavy \| mixed` | 0.525 ± 0.074 | 0.535 ± 0.041 | **1.060 ± 0.111** |
| `mixed \| mixed` | 0.515 ± 0.028 | 0.518 ± 0.034 | **1.033 ± 0.051** |
| `cpu-heavy \| cpu-heavy` | 0.513 ± 0.015 | 0.516 ± 0.031 | **1.029 ± 0.046** |
| `cpu-heavy \| mem-heavy` | 0.498 ± 0.022 | 0.525 ± 0.022 | **1.024 ± 0.038** |
| `cpu-heavy \| mixed` | 0.496 ± 0.024 | 0.527 ± 0.007 | **1.022 ± 0.020** |
| `mixed \| light` | 0.193 ± 0.039 | 0.000 ± 0.000 | **0.193 ± 0.039** |
| `mem-heavy \| light` | 0.154 ± 0.054 | 0.000 ± 0.000 | **0.154 ± 0.054** |
| `cpu-heavy \| light` | 0.117 ± 0.069 | 0.000 ± 0.000 | **0.117 ± 0.069** |
| `light \| light` | 0.042 ± 0.007 | 0.046 ± 0.000 | **0.089 ± 0.007** |

![Measured Interference Heatmap](results/plots/measured_interference_heatmap.png)

**Honest Noise & Validity Assessment**:
- `max_baseline_CV = 7.6%`, `median_pair_CV = 9.1%`: pinning to `--cpuset-cpus=0-1` made the matrix reproducible enough to clearly distinguish heavy-heavy contention (`1.02–1.10`) from heavy-light (`0.12–0.19`) and light-light (`0.09`).
- Caveat: on a 2-core pinned slice, `stress-ng --vm 2` also consumes 2 full CPU threads while writing memory, so `cpu-heavy | mem-heavy` (`1.024`) includes both CPU time-sharing and memory-bus contention, while `mem-heavy | mem-heavy` (`1.095`) captures an additional ~7% memory/LLC penalty above pure CPU sharing (`1.029`). Laptop thermal/turbo throttling explains the 7.6% baseline CV on `cpu-heavy`.

---

## Phase 4 Results: Real Kubernetes (`kind`) Prototype

Executed live on a 4-node `kind` cluster (`kind-control-plane` + `kind-worker`, `kind-worker2`, `kind-worker3`, Kubernetes `v1.32.2`, `metrics-server` with `--kubelet-insecure-tls` and `--metric-resolution=15s`).
- **Config (`results/k8s/k8s_metadata.json`)**: `10` stateless Deployments (`replicas=1`, explicit CPU/memory requests & limits), `10` dynamic steps, `seed=42`, `settle_seconds=16`, logical worker capacity `4.0` CPU / `4096` MiB (`80%` headroom), interference source = **`matrix`** (`data/measured_interference.json`), `w1=10`, `w2=2`, `w3=5`, `change_threshold=0.15`, `hysteresis_steps=5`.
- **Per-step CSVs** (same schema as simulation): `results/k8s/k8s_<method>.csv` and `results/k8s/k8s_summary.csv`.

| Method | Mean Active Nodes | Mean Interference | Total Pod Migrations | Migration Cost (GiB) | Overloaded Node-Steps | Re-optimizations | Mean Solve Time (s) |
|---|---:|---:|---:|---:|---:|---:|---:|
| First Fit | 2.00 | 14.699 | 20 | 4.74 | 0 | 10 | 0.0000 |
| Best Fit | 2.00 | 15.761 | 25 | 5.61 | 0 | 10 | 0.0000 |
| ILP (no interf.) | 1.90 | 15.556 | 9 | 1.61 | 0 | 10 | 0.1517 |
| ILP (no mig.) | 3.00 | 7.865 | 71 | 13.42 | 0 | 10 | 6.4144 |
| **ILP (full)** | **3.00** | **8.024** | **0** | **0.00** | **0** | **10** | **2.5360** |

![Phase 4 Real Kubernetes Comparison](results/plots/k8s_comparison.png)
![Phase 4 Real Kubernetes Step Trajectories](results/plots/step_traces_k8s.png)

### Key Takeaways from the Live `kind` Experiment
- **Interference vs. consolidation**: `First Fit` (`14.70`), `Best Fit` (`15.76`), and `ILP (no interf.)` (`15.56`, spiking to `31.60` when consolidating onto 1 node at step 9) suffer roughly **2× higher pairwise interference** than `ILP (full)` (`8.02`).
- **Migration cost prevents thrashing**: `ILP (no mig.)` achieves marginally lower interference (`7.865` vs `8.024`, a `2%` difference), **but triggers 71 pod restarts (`13.42` GiB moved) in just 10 steps** by shuffling pods across symmetric nodes. `ILP (full)` recognizes that the `0.159` interference gap (`w2 * 0.159 = 0.318`) does not justify the memory-proportional migration cost and avoids all unnecessary restarts (`0` migrations).
- **Live Kubernetes observation**: On step 0 of `best_fit`, patching 7 Deployments simultaneously caused one 90s rollout-readiness wait timeout due to concurrent container recreation on the single-laptop Docker engine; `ilp_full` avoided this completely by eliminating unnecessary migrations.

---

## Limitations

1. **Shared laptop CPU & memory**: All Docker containers (Phase 3) and all 4 `kind` nodes (Phase 4) run on a single ASUS TUF A15 laptop (16 logical CPUs, ~7.66 GiB allocated to Docker Desktop WSL2). Even with CPU pinning (`--cpuset-cpus=0-1`), background OS processes and laptop thermal/turbo frequency scaling introduce variance (~7.6% baseline CV).
2. **Logical capacities**: The `4.0` CPU / `4096` MiB per-node capacities in `config.yaml` are logical limits enforced by our ILP and controller rather than physically separate bare-metal hosts.
3. **Small scale & solver bottleneck**: Exact ILP with linearized pairwise variables (`O(N^2 * M)`) using open-source CBC solves reliably up to ~20–25 containers; larger clusters (`N = 35, 50`) hit solver time limits and require the incremental greedy fallback.
4. **Stateless migration only**: Kubernetes migrations are implemented by patching a Deployment's `nodeSelector` (`kubernetes.io/hostname`) with `strategy.type=Recreate`, which terminates and recreates the pod on the target node. In-memory state is lost (no live CRIU checkpoint/restore), and migration cost is modeled as a linear function of pod memory size rather than measured network transfer time.
5. **Synthetic workloads & `metrics-server` lag**: Both the 100-step simulator traces and the live `workload_runner.py` / `stress-ng` pods are synthetic approximations rather than real microservice traffic traces. In Phase 4, `metrics-server` scrapes on a 15-second window, so newly migrated pods briefly fall back to their configured target demands until the next scrape cycle.
