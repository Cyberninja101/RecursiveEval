"""Server side of the env API: metered verification, submits, hidden evaluation."""
from __future__ import annotations

import statistics
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from typing import TYPE_CHECKING

from envs.postgres import family
from harness.ledger import JsonlLog, new_id

if TYPE_CHECKING:
    from harness.orchestrator import RunState


class GateError(Exception):
    def __init__(self, violations: list[str]):
        super().__init__("; ".join(violations))
        self.violations = violations


class EnvService:
    def __init__(self, run: "RunState", bench, hidden: "HiddenEvaluator", prices):
        self.run, self.bench, self.hidden, self.prices = run, bench, hidden, prices
        self.task = run.task
        self.verify_log = JsonlLog(run.dir / "verify.jsonl")
        self._seed_lock = threading.Lock()
        self._n_verify = 0

    def task_view(self) -> dict:
        tiers = {t: family.TIER_SPECS[t] for t in self.task["tiers"]}
        return {"task": family.public_task_view(self.task),
                "prices": self.prices.public_view(tiers, family.LOADGEN_SPEC),
                "budget": self.run.budget.snapshot()}

    def _dev_seed(self) -> int:
        with self._seed_lock:
            self._n_verify += 1
            return 1_000_003 * (self.run.seed + 1) + self._n_verify

    def verify(self, config: dict, tier: str, scenarios: list[str] | None, fidelity_s: int) -> dict:
        task = self.task
        bad = []
        if fidelity_s not in task["verify_fidelities_s"]:
            bad.append(f"fidelity_s must be one of {task['verify_fidelities_s']}")
        scenarios = list(scenarios or task["scenarios"])
        bad += [f"scenario {s} not in task {task['scenarios']}" for s in scenarios if s not in task["scenarios"]]
        norm, gate_bad = family.check_gates(config, tier, task)
        if bad or gate_bad:
            raise GateError(bad + gate_bad)  # free: nothing ran
        spec = family.bench_spec(task, norm, tier, scenarios, fidelity_s, self._dev_seed(),
                                 task["warmup_s"], check_invariants=False)
        tier_spec = family.TIER_SPECS[tier]
        hold = self.prices.verify_cost(tier_spec, family.LOADGEN_SPEC, spec["timeout_s"])
        res = self.run.budget.reserve(hold)  # BudgetExhausted -> 402
        verify_id = new_id("ver")
        t0 = time.time()
        try:
            out = self.bench.run(spec)
        except Exception as e:  # unknown duration: charge the full hold, never under-meter
            out = {"ok": False, "scenarios": {}, "errors": [f"{type(e).__name__}: {e}"],
                   "machine_seconds": spec["timeout_s"]}
        machine_s = min(float(out.get("machine_seconds", spec["timeout_s"])), spec["timeout_s"])
        usd = self.prices.verify_cost(tier_spec, family.LOADGEN_SPEC, machine_s)
        res.settle(usd)
        results = {sid: {**st, "E_dev": family.efficiency(st, tier, self.prices)}
                   for sid, st in out.get("scenarios", {}).items()}
        chash = family.config_hash(norm, tier)
        self.run.ledger.append("verify", usd, machine_s, "machine_s", tier=tier, fidelity_s=fidelity_s,
                               scenarios=scenarios, config_hash=chash, verify_id=verify_id)
        self.verify_log.append({
            "verify_id": verify_id, "t_wall": t0, "wall_s": time.time() - t0, "config": config,
            "config_norm": norm, "config_hash": chash, "tier": tier, "scenarios": scenarios,
            "fidelity_s": fidelity_s, "ok": out.get("ok", False), "results": results,
            "errors": out.get("errors", [])[:5], "machine_seconds": machine_s, "usd": usd,
            "spent_after": self.run.budget.spent,
        })
        return {"verify_id": verify_id, "ok": out.get("ok", False), "results": results,
                "errors": [e[-500:] for e in out.get("errors", [])[:5]], "machine_seconds": machine_s,
                "usd_charged": usd, "budget": self.run.budget.snapshot()}

    def submit(self, config: dict, tier: str) -> dict:
        norm, bad = family.check_gates(config, tier, self.task)
        rec = {"incumbent_id": new_id("inc"), "t_wall": time.time(), "run_id": self.run.run_id,
               "cost_at_submit": self.run.budget.spent, "config": config, "config_norm": norm, "tier": tier,
               "config_hash": family.config_hash(norm, tier), "gate_violations": bad}
        self.run.submits.append(rec)
        self.hidden.enqueue(self.run, rec)
        # Hidden results are never returned to the loop.
        return {"incumbent_id": rec["incumbent_id"], "accepted": not bad, "gate_violations": bad}


class HiddenEvaluator:
    """Long, repeated load tests on sealed seeds. Paid by the harness, never shown to loops."""

    def __init__(self, bench, prices, salt: str, max_workers: int = 4):
        self.bench, self.prices, self.salt = bench, prices, salt
        self.pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="hidden")
        self.pending: dict[str, list] = defaultdict(list)
        self._lock = threading.Lock()

    def evaluate_config(self, task: dict, config_norm: dict, tier: str) -> dict:
        he = task["hidden_eval"]
        per_s, machine_s = {}, 0.0
        for sid in task["scenarios"]:
            reps = []
            for r in range(he["repeats"]):
                spec = family.bench_spec(task, config_norm, tier, [sid], he["duration_s"],
                                         family.hidden_seed(task, sid, r, self.salt), task["warmup_s"],
                                         check_invariants=True)
                out = self.bench.run(spec)
                machine_s += float(out.get("machine_seconds", 0))
                st = out.get("scenarios", {}).get(sid)
                if st is None:
                    reps.append({"E": 0.0, "stats": None, "invariant_ok": False, "errors": out.get("errors")})
                else:
                    reps.append({"E": family.efficiency(st, tier, self.prices), "stats": st,
                                 "invariant_ok": bool((out.get("invariant") or {}).get("ok"))})
            Es = [x["E"] for x in reps]
            med = sorted(reps, key=lambda x: x["E"])[len(reps) // 2]  # median repeat (README aggregate: median)
            per_s[sid] = {"E": statistics.median(Es), "E_repeats": Es, "stats": med["stats"],
                          "invariant_ok": all(x["invariant_ok"] for x in reps)}
        return {"scenarios": per_s, "machine_seconds": machine_s}

    def score(self, task: dict, ev: dict) -> dict:
        """Gates G1/G5 + q from frozen references (None while the task is uncalibrated)."""
        failures = []
        for sid, s in ev["scenarios"].items():
            if not s["invariant_ok"]:
                failures.append(f"G1: correctness invariant failed in {sid}")
            if s["stats"] is None or s["stats"]["error_rate"] > 0.001:
                failures.append(f"G5: error rate above 0.1% in {sid}")
        ref = task.get("reference") or {}
        q_s = {}
        for sid, s in ev["scenarios"].items():
            ed, er = (ref.get("E_default") or {}).get(sid), (ref.get("E_ref") or {}).get(sid)
            q_s[sid] = None if ed is None or er is None or er == ed else min(1.0, max(0.0, (s["E"] - ed) / (er - ed)))
        q = None if any(v is None for v in q_s.values()) else sum(q_s.values()) / len(q_s)
        if failures:
            q = 0.0
        return {"q_s": q_s, "q": q, "gate_failures": failures,
                "E": {sid: s["E"] for sid, s in ev["scenarios"].items()},
                "E_mean": sum(s["E"] for s in ev["scenarios"].values()) / len(ev["scenarios"])}

    def enqueue(self, run: "RunState", rec: dict) -> None:
        cap = run.task["hidden_eval"].get("max_per_run", 20)
        with self._lock:
            if run.n_hidden >= cap:
                run.incumbents_log.append({**rec, "hidden": "skipped_cap", "q": None})
                return
            run.n_hidden += 1
            self.pending[run.run_id].append(self.pool.submit(self._eval, run, rec))

    def _eval(self, run: "RunState", rec: dict) -> None:
        try:
            if rec["gate_violations"]:
                row = {"q": 0.0, "q_s": {}, "E": {}, "E_mean": 0.0, "gate_failures": rec["gate_violations"],
                       "hidden_machine_seconds": 0.0}
            else:
                ev = self.evaluate_config(run.task, rec["config_norm"], rec["tier"])
                row = {**self.score(run.task, ev), "hidden_machine_seconds": ev["machine_seconds"],
                       "scenarios": ev["scenarios"]}
            run.incumbents_log.append({**rec, "hidden": "done", **row})
        except Exception as e:
            run.incumbents_log.append({**rec, "hidden": "error", "q": None, "error": f"{type(e).__name__}: {e}"})

    def drain(self, run_id: str, timeout: float | None = None) -> None:
        with self._lock:
            futs = list(self.pending.get(run_id, []))
        wait(futs, timeout=timeout)
