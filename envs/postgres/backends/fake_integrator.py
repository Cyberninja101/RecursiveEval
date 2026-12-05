"""Fake Postgres environment integrator: stands in for the teammate's orchestrator until it exists.

It takes one trial spec (harness.trial.trial_spec), "applies" the candidate to a pretend DB container, "runs" the
workload with FakeBench's synthetic performance surface, and returns a trial result shaped like the integration
plan's sample, plus the provisional `output`/`targets` fields. Numbers are synthetic, NOT a model of Postgres.

Edits are opaque here: recorded and echoed in `output`, never interpreted (their semantics aren't agreed yet).

Fault injection for tests counts DEV trials only (hidden trials run on background threads):
    FakeIntegrator(faults={"correctness_fail": {2}, "malformed": {3}, "raise": {4},
                           "infra_error": {5}, "candidate_error": {6}, "timeout": {7}})
"""
from __future__ import annotations

import threading

from envs.postgres.backends.fake import FakeBench, _kb
from envs.postgres.family import TIER_SPECS

COMPLIANCE_TARGET = 0.99
ERROR_FRACTION_MAX = 0.001


class FakeIntegrator:
    def __init__(self, faults: dict | None = None, noise: float = 0.15):
        self.bench = FakeBench(noise)
        self.faults = {k: set(v) for k, v in (faults or {}).items()}
        self.dev_calls = 0
        self.received: list[dict] = []  # every trial spec, for tests
        self._lock = threading.Lock()

    def _fault(self, ts: dict) -> str | None:
        if ts["mode"] != "dev":
            return None
        with self._lock:
            self.dev_calls += 1
            n = self.dev_calls
        return next((k for k, calls in self.faults.items() if n in calls), None)

    def run_trial(self, ts: dict) -> dict:
        self.received.append(ts)
        fault = self._fault(ts)
        if fault == "raise":
            raise RuntimeError("fake integrator crashed")
        if fault == "malformed":
            return {"schema_version": 1, "status": "complete", "score": 0.5}
        sc, cand = ts["scenario"], ts["candidate"]
        cfg, edits = cand["config"], cand.get("edits") or []
        setup_s, warm, dur = 4.2, float(ts["warmup_s"]), float(sc["duration_s"])
        base = {"schema_version": 1, "trial_id": ts["trial_id"], "task_id": ts["task_id"],
                "task_revision": ts["task_revision"], "candidate_hash": ts["candidate_hash"], "mode": ts["mode"],
                "artifacts": {"client_log": "client.jsonl", "checks": "checks.json"}}
        log = [f"[setup] PostgreSQL 17 (fake) ready on tier {ts['tier']} ({ts['tier_spec']['vcpu']} vCPU, "
               f"{ts['tier_spec']['mem_mib']} MiB) in {setup_s} s"]
        log += [f"[apply] {k} = '{v}'" for k, v in sorted(cfg.items())]
        log += [f"[apply] edit {i + 1}: op={e['op']} keys={sorted(k for k in e if k != 'op')} "
                f"(recorded; the fake does not interpret edits)" for i, e in enumerate(edits)]
        if fault in ("infra_error", "candidate_error", "timeout"):
            msg = {"infra_error": "load generator container exited 137 before the measured phase",
                   "candidate_error": "FATAL:  could not apply edit 1: permission denied",
                   "timeout": "trial deadline exceeded during measurement"}[fault]
            return {**base, "status": fault, "passed_targets": False, "score": {"value": None, "version": 1},
                    "gates": {}, "metrics": {}, "resources": {"tier": ts["tier"]},
                    "time_s": {"setup": setup_s, **({"measurement": dur} if fault == "timeout" else {})},
                    "error": msg, "output": "\n".join(log + [f"[error] {msg}"])}

        spec = {"seed": ts["seed"], "config": cfg, "tier": ts["tier"], "tier_spec": ts["tier_spec"],
                "clients": ts["clients"], "scenarios": [sc], "warmup_s": warm}
        st = self.bench.run(spec)["scenarios"][sc["id"]]
        rate = sc["rate_tps"]
        err = st["error_rate"]
        correctness = fault != "correctness_fail"
        targets = {
            "p99_ms_max": {"value": round(st["p99_ms"], 3), "threshold": sc["latency_cap_ms"],
                           "passed": st["p99_ms"] <= sc["latency_cap_ms"]},
            "goodput_tps_min": {"value": round(st["good_tps"], 3), "threshold": round(COMPLIANCE_TARGET * rate, 3),
                                "passed": st["good_tps"] >= COMPLIANCE_TARGET * rate},
            "error_fraction_max": {"value": round(err, 6), "threshold": ERROR_FRACTION_MAX,
                                   "passed": err <= ERROR_FRACTION_MAX},
        }
        # Synthetic task score in [0, 1]: share of offered load served on time, discounted for bigger tiers.
        tier_discount = (TIER_SPECS["S"]["vcpu"] / ts["tier_spec"]["vcpu"]) ** 0.5
        score = min(1.0, st["good_tps"] / rate) * tier_discount if rate else 0.0
        log.append(f"[workload] {sc['id']}: offered {rate} tps for {dur:g} s after {warm:g} s warm-up")
        if _kb(cfg.get("max_wal_size"), 1024 ** 2) < 1024 ** 2:
            log.append("[postgres] LOG:  checkpoints are occurring too frequently (9 seconds apart)")
        if int(cfg.get("max_connections", 100)) < ts["clients"] + 3:
            log.append("[postgres] FATAL:  sorry, too many clients already")
        log.append(f"[checks] correctness {'ok' if correctness else 'FAILED: 3 rows in pgbench_accounts differ from the oracle'}"
                   f"; resource_limits ok")
        return {
            **base, "status": "complete",
            "passed_targets": all(t["passed"] for t in targets.values()),
            "score": {"value": round(score, 4), "version": 1},
            "gates": {"correctness": correctness, "resource_limits": True},
            "metrics": {"p50_ms": round(st["p50_ms"], 3), "p95_ms": round(st["p95_ms"], 3),
                        "p99_ms": round(st["p99_ms"], 3), "goodput_tps": round(st["good_tps"], 3),
                        "offered": st["n_scheduled"], "error_fraction": round(err, 6)},
            "targets": targets,
            "resources": {"tier": ts["tier"], "cpu_seconds": round(dur * ts["tier_spec"]["vcpu"] * 0.7, 1),
                          "peak_memory_mib": int(ts["tier_spec"]["mem_mib"] * 0.6)},
            "time_s": {"setup": setup_s, "warmup": warm, "measurement": dur, "checks": 1.5},
            "output": "\n".join(log),
        }
