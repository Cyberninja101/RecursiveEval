"""Deterministic synthetic 'Postgres' for harness tests. NOT a model of real Postgres.

It gives the right shape (tiers matter, a few knobs matter, short runs are noisier,
overload fails the SLO) so metering, gates, hidden eval and loops can be exercised
end to end without Docker or Modal. Runs instantly; machine_seconds are simulated.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import re


def _kb(v: str | None, default_kb: float) -> float:
    if v is None:
        return default_kb
    m = re.fullmatch(r"(-?\d+)kB", str(v))
    return float(m.group(1)) if m else default_kb


class FakeBench:
    def __init__(self, noise: float = 0.15):
        self.noise = noise
        self.calls = 0

    def capacity(self, spec: dict) -> tuple[float, float]:
        """(capacity_tps, service_ms)"""
        cfg, ts = spec["config"], spec["tier_spec"]
        ram_kb = ts["mem_mib"] * 1024
        ratio = _kb(cfg.get("shared_buffers"), 128 * 1024) / ram_kb
        f_sb = max(0.3, math.exp(-(math.log(max(ratio, 1e-3) / 0.25) ** 2) / 2))
        f_wal = 0.6 + 0.4 * min(1.0, _kb(cfg.get("max_wal_size"), 1024**2) / (4 * 1024**2))
        f_comp = 1.03 if cfg.get("wal_compression") in ("lz4", "zstd") else 1.0
        f = f_sb * f_wal * f_comp
        return 220 * ts["vcpu"] ** 0.8 * f, 2.0 / f

    def _scenario(self, spec: dict, sc: dict, rng: random.Random) -> dict:
        cap, svc = self.capacity(spec)
        dur, L, r = sc["duration_s"], sc["latency_cap_ms"], sc["rate_tps"]
        windows = [(r, dur)]
        if sc["id"] == "S2":
            sd = sc["spike_fraction"] * dur
            windows = [(r, dur - sd), (r * sc["spike_multiplier"], sd)]
        max_conn = int(spec["config"].get("max_connections", 100))
        need_conn = spec["clients"] * (2 if sc["id"] == "S2" else 1) + 3
        conn_fail = 0.3 if max_conn < need_conn else 0.0
        noise_sd = self.noise / math.sqrt(max(dur, 1) / 10)
        n_sched = n_good = n_late = n_skip = n_fail = 0
        p99 = 0.0
        for rate, secs in windows:
            util = rate / cap
            if util < 1:
                frac_good = 1 - math.exp(-L * (1 - util) / svc)
                p99_w = svc / (1 - util) * 4.6
            else:
                frac_good = 0.5 / util
                p99_w = L * 3
            frac_good *= min(1.0, max(0.0, rng.gauss(1.0, noise_sd)))
            sched = int(rate * secs)
            fail = int(sched * conn_fail)
            good = int((sched - fail) * frac_good)
            skip = int((sched - fail - good) * (0.6 if util >= 1 else 0.0))
            n_sched += sched
            n_fail += fail
            n_good += good
            n_skip += skip
            n_late += sched - fail - good - skip
            p99 = max(p99, p99_w)
        n_completed = n_good + n_late
        compliance = n_good / n_sched if n_sched else 0.0
        return {
            "n_scheduled": n_sched, "n_completed": n_completed, "n_good": n_good, "n_late": n_late,
            "n_skipped": n_skip, "n_failed": n_fail, "p50_ms": svc * 1.2, "p95_ms": p99 * 0.6,
            "p99_ms": p99, "good_tps": n_good / dur, "slo_compliance": compliance,
            "error_rate": n_fail / n_sched if n_sched else 0.0,
            "slo_met": compliance >= 0.99 and p99 <= L, "duration_s": dur, "latency_cap_ms": L,
            "by_script": {},
        }

    def run(self, spec: dict) -> dict:
        self.calls += 1
        key = json.dumps([spec["seed"], spec["config"], spec["tier"]], sort_keys=True)
        rng = random.Random(int(hashlib.sha256(key.encode()).hexdigest()[:12], 16))
        scen = {sc["id"]: self._scenario(spec, sc, rng) for sc in spec["scenarios"]}
        machine_s = 6 + sum(spec["warmup_s"] + sc["duration_s"] + 1 for sc in spec["scenarios"])
        inv = None
        if spec.get("check_invariants"):
            machine_s += 3
            inv = {"sums": [0, 0, 0, 0], "ok": True}
        return {"ok": True, "scenarios": scen, "phases": {"simulated": True}, "errors": [],
                "invariant": inv, "machine_seconds": float(machine_s)}
