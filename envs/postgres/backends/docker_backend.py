"""Local Docker bench backend. UNTESTED here (Docker daemon not running at time of writing).

One container per verification: fresh pre-initialized data, no network, CPU/memory caps
= tier + loadgen (v0 single-container topology, see bench_runner.py).
"""
from __future__ import annotations

import json
import subprocess
import threading
import time

from envs.postgres.family import BENCH_DIR


class DockerBench:
    """Benches are serialized: concurrent containers on one host would distort each other's numbers
    (hidden evals, parallel train tasks and loop verifies all share this backend)."""

    def __init__(self, image_prefix: str = "allocbench-pg", build: bool = True):
        self.image_prefix = image_prefix
        self.build = build
        self._built: set[int] = set()
        self._lock = threading.Lock()

    def image(self, scale: int) -> str:
        tag = f"{self.image_prefix}:s{scale}"
        if self.build and scale not in self._built:
            subprocess.run(["docker", "build", "-t", tag, "--build-arg", f"SCALE={scale}", str(BENCH_DIR)],
                           check=True)
            self._built.add(scale)
        return tag

    def run(self, spec: dict) -> dict:
        with self._lock:
            return self._run(spec)

    def _run(self, spec: dict) -> dict:
        ts, lg = spec["tier_spec"], spec["loadgen_spec"]
        cpus = ts["vcpu"] + lg["vcpu"]
        mem = ts["mem_mib"] + lg["mem_mib"]
        cmd = ["docker", "run", "--rm", "--network", "none", f"--cpus={cpus}", f"--memory={mem}m",
               "--shm-size=256m", self.image(spec["scale"]),
               "gosu", "postgres", "python3", "/bench/bench_runner.py", "--spec", json.dumps(spec)]
        t0 = time.monotonic()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=spec["timeout_s"])
        except subprocess.TimeoutExpired:
            return {"ok": False, "scenarios": {}, "errors": ["bench timed out (hard cap = budget hold)"],
                    "invariant": None, "machine_seconds": float(spec["timeout_s"])}
        lines = [l for l in p.stdout.splitlines() if l.startswith("{")]
        if not lines:
            return {"ok": False, "scenarios": {}, "errors": [f"no runner output; rc={p.returncode}",
                                                             p.stderr[-2000:]],
                    "invariant": None, "machine_seconds": time.monotonic() - t0}
        return json.loads(lines[-1])
