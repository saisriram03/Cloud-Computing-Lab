"""Lightweight dynamic CPU/memory load generator for Kubernetes workload pods (Phase 4).

Supports live load changes WITHOUT restarting the pod by watching `/tmp/target_load.json`:
    {"cpu": 0.95, "mem": 256}

Also measures actual achieved CPU work throughput (`ops_per_sec` and `ops_per_core`)
every second and writes it to `/tmp/throughput.json` so Phase 4 can honestly compare
both modelled interference and real measured pod throughput.
"""

from __future__ import annotations

import json
import math
import os
import signal
import sys
import threading
import time
from pathlib import Path

STOP = False
TARGET_LOCK = threading.Lock()
TARGET_CPU = 0.25
TARGET_MEM_MIB = 64
MAX_WORKERS = 2
CONTROL_FILE = Path("/tmp/target_load.json")
THROUGHPUT_FILE = Path("/tmp/throughput.json")

OPS_LOCK = threading.Lock()
OPS_COUNTER = 0


def _handle_stop(signum, frame):
    global STOP
    STOP = True


def _cpu_worker(worker_idx: int) -> None:
    """Burn CPU for this worker's share of TARGET_CPU on a 100ms duty cycle."""
    global OPS_COUNTER
    period = 0.1
    x = 1.0001 + worker_idx * 0.1
    while not STOP:
        with TARGET_LOCK:
            cpu = TARGET_CPU
        duty = min(1.0, max(0.0, cpu - worker_idx))
        if duty <= 0.005:
            time.sleep(period)
            continue

        t0 = time.perf_counter()
        busy = period * duty
        local_ops = 0
        while (time.perf_counter() - t0) < busy and not STOP:
            # Batch 50 math ops per clock check to keep timing overhead negligible
            for _ in range(50):
                x = math.sin(x) * math.cos(x) + 1.0001
            local_ops += 50

        with OPS_LOCK:
            OPS_COUNTER += local_ops

        rem = period - (time.perf_counter() - t0)
        if rem > 0.001 and not STOP:
            time.sleep(rem)


def _resize_memory(blocks: list[bytearray], desired_mib: int) -> None:
    """Grow or shrink resident memory blocks to `desired_mib` MiB."""
    desired = max(16, int(desired_mib))
    while len(blocks) < desired:
        blk = bytearray(1024 * 1024)
        for i in range(0, len(blk), 4096):
            blk[i] = 1
        blocks.append(blk)
    while len(blocks) > desired:
        blocks.pop()


def main() -> None:
    global TARGET_CPU, TARGET_MEM_MIB, OPS_COUNTER

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    name = os.environ.get("WORKLOAD_NAME", "workload")
    TARGET_CPU = float(os.environ.get("CPU_CORES", "0.25"))
    TARGET_MEM_MIB = int(round(float(os.environ.get("MEM_MIB", "64"))))

    mem_blocks: list[bytearray] = []
    _resize_memory(mem_blocks, TARGET_MEM_MIB)

    for idx in range(MAX_WORKERS):
        t = threading.Thread(target=_cpu_worker, args=(idx,), daemon=True)
        t.start()

    print(
        f"[{name}] started: target_cpu={TARGET_CPU:.2f} cores, target_mem={TARGET_MEM_MIB} MiB",
        flush=True,
    )

    last_mtime = 0.0
    last_ts = time.perf_counter()
    tick = 0
    while not STOP:
        if CONTROL_FILE.exists():
            try:
                mtime = CONTROL_FILE.stat().st_mtime
                if mtime > last_mtime:
                    data = json.loads(CONTROL_FILE.read_text(encoding="utf-8"))
                    new_cpu = float(data.get("cpu", TARGET_CPU))
                    new_mem = int(round(float(data.get("mem", TARGET_MEM_MIB))))
                    with TARGET_LOCK:
                        TARGET_CPU = max(0.02, min(float(MAX_WORKERS), new_cpu))
                        TARGET_MEM_MIB = new_mem
                    _resize_memory(mem_blocks, new_mem)
                    last_mtime = mtime
                    print(
                        f"[{name}] updated load: target_cpu={TARGET_CPU:.2f}, target_mem={TARGET_MEM_MIB} MiB",
                        flush=True,
                    )
            except Exception as exc:
                print(f"[{name}] failed to read control file: {exc}", flush=True)

        now = time.perf_counter()
        dt = now - last_ts
        if dt >= 1.0:
            with OPS_LOCK:
                ops = OPS_COUNTER
                OPS_COUNTER = 0
            with TARGET_LOCK:
                cur_cpu = TARGET_CPU
                cur_mem = TARGET_MEM_MIB
            ops_per_sec = ops / dt
            ops_per_core = ops_per_sec / max(cur_cpu, 0.02)
            payload = {
                "ops_per_sec": round(ops_per_sec, 1),
                "ops_per_core": round(ops_per_core, 1),
                "target_cpu": round(cur_cpu, 3),
                "target_mem_mib": cur_mem,
            }
            try:
                THROUGHPUT_FILE.write_text(json.dumps(payload), encoding="utf-8")
            except Exception:
                pass
            last_ts = now

        if mem_blocks:
            blk = mem_blocks[tick % len(mem_blocks)]
            blk[0] = (blk[0] + 1) % 255
        tick += 1
        time.sleep(0.5)

    print(f"[{name}] exiting cleanly", flush=True)
    sys.exit(0)


if __name__ == "__main__":
    main()
