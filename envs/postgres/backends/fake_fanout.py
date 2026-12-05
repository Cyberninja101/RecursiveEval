"""Docker-free stand-in for LocalDockerBench on PGD-FANOUT-01: same `allocbench.verify_run/1` shape, numbers
shaped like the teammates' first calibration (tier S, 600 tps): the naive join-on-read bundle saturates
(~1% on time), an inbox/hybrid bundle ~98.6%. Keys on the bundle TEXT (it never runs SQL). Fast tests only."""
from __future__ import annotations

import random
from pathlib import Path

from envs.postgres.local_runner import SCHEMA

NAIVE = {1: 0.008, 2: 0.06, 4: 0.35}


class FakeFanoutBench:
    def __init__(self, faults: dict | None = None, noise: float = 0.003, seed: int = 0):
        self.faults = {k: set(v) for k, v in (faults or {}).items()}  # kind -> {trial numbers, 1-based}
        self.noise, self.rng = noise, random.Random(seed)
        self.received: list[dict] = []

    def run(self, spec: dict) -> dict:
        self.received.append(spec)
        n = len(self.received)
        bundle = Path(spec["bundle_path"]).read_text()
        base = {"schema": SCHEMA, "trial_id": f"fake-{n}", "task_id": spec.get("task_id"),
                "phases": {"data_load_s": 3.0, "bundle_load_s": 0.5}, "checks": [], "invariant": None, "errors": [],
                "resources": dict(spec["tier_spec"])}
        if n in self.faults.get("infra_error", ()):
            return {**base, "ok": False, "status": "infra_error", "scenarios": {}, "machine_seconds": 2.0,
                    "errors": ["verifier: docker daemon went away (fake)"]}
        if "SYNTAX ERROR" in bundle:
            return {**base, "ok": False, "status": "artifact_error", "scenarios": {}, "machine_seconds": 5.0,
                    "errors": ["bundle_load: bundle failed: ERROR:  syntax error at or near \"SYNTAX\""]}
        vcpu = spec["tier_spec"]["vcpu"]
        inbox = "inbox" in bundle.lower()
        broken = "BROKEN" in bundle
        scenarios, machine_s = {}, 8.0
        for sc in spec["scenarios"]:
            frac = 0.986 + 0.004 * (vcpu > 1) if inbox else NAIVE.get(vcpu, 0.35)
            frac = max(0.0, min(1.0, frac + self.rng.gauss(0, self.noise)))
            sched = int(sc["rate_tps"] * sc["duration_s"])
            good = int(round(frac * sched))
            p99 = round(sc["latency_cap_ms"] * (0.4 if frac > 0.99 else 1.2 if frac > 0.9 else 40), 3)
            gate = lambda name, ok, v: {"id": "G1", "kind": "gate", "name": name, "passed": ok, "value": v,  # noqa
                                        "threshold": 0, "unit": "items", "detail": ""}
            st = {"n_scheduled": sched, "n_completed": sched, "n_good": good, "n_late": sched - good, "n_skipped": 0,
                  "n_failed": 0, "p50_ms": round(p99 / 4, 3), "p95_ms": round(p99 / 1.5, 3), "p99_ms": p99,
                  "good_tps": good / sc["duration_s"], "slo_compliance": frac, "error_rate": 0.0,
                  "slo_met": frac >= 0.99 and p99 <= sc["latency_cap_ms"], "duration_s": sc["duration_s"],
                  "latency_cap_ms": sc["latency_cap_ms"], "n_offered": sched,
                  "by_script": {"post": {"n_completed": sched // 7, "p50_ms": p99 / 3, "p99_ms": p99 * 1.5},
                                "feed": {"n_completed": sched - sched // 7, "p50_ms": p99 / 4, "p99_ms": p99}},
                  "probe": {"n": 40, "fresh": 34 if broken else 40, "missing": 6 if broken else 0, "wrong": 0,
                            "dup": 0, "misordered": 0, "unanswered": 0},
                  "checks": [gate("feed_items_invalid", True, 0), gate("settled_posts_missing", not broken, 6 * broken),
                             gate("fresh_probe_fraction", not broken, 0.85 if broken else 1.0),
                             {"id": "G5", "kind": "gate", "name": "error_rate", "passed": True, "value": 0.0,
                              "threshold": 0.001, "unit": "fraction", "detail": ""}]}
            scenarios[sc["id"]] = st
            machine_s += spec["warmup_s"] + sc["duration_s"] + spec.get("settle_s", 0)
        return {**base, "ok": True, "status": "ok", "scenarios": scenarios, "invariant": {"ok": not broken},
                "machine_seconds": machine_s, "sut_bytes_after_load": 4_000_000, "sut_bytes_after_run": 4_200_000}
