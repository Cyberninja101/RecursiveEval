"""Server side of the env API: metered verification, submits, hidden evaluation."""
from __future__ import annotations

import statistics
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from typing import TYPE_CHECKING

from envs.postgres import family
from harness import trial, verify_modes
from harness.ledger import BudgetExhausted, JsonlLog, new_id

if TYPE_CHECKING:
    from harness.orchestrator import RunState


class GateError(Exception):
    def __init__(self, violations: list[str]):
        super().__init__("; ".join(violations))
        self.violations = violations


class EnvService:
    def __init__(self, run: "RunState", bench, hidden: "HiddenEvaluator", prices, verify_mode: str = "current"):
        self.run, self.bench, self.hidden, self.prices = run, bench, hidden, prices
        self.task = run.task
        self.verify_mode = verify_mode  # ablation (harness/verify_modes.py); "current" = one trial per verify
        self._best_score: float | None = None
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

    def _bundle_file(self, text: str | None) -> tuple[str | None, str | None]:
        """Write the candidate artifact (SQL bundle or policy .py) on the trusted side; the runner reads it here."""
        if text is None:
            return None, None
        sha = family.bundle_sha(text)
        d = self.run.dir / "bundles"
        d.mkdir(exist_ok=True)
        path = d / f"{sha}.{'py' if family.is_policy(self.task) else 'sql'}"
        if not path.exists():
            path.write_text(text)
        return str(path.resolve()), sha

    def verify(self, config: dict, tier: str, scenarios: list[str] | None, fidelity_s: int,
               edits: list | None = None, bundle_sql: str | None = None, policy_py: str | None = None) -> dict:
        task = self.task
        bad = []
        if fidelity_s not in task["verify_fidelities_s"]:
            bad.append(f"fidelity_s must be one of {task['verify_fidelities_s']}")
        scenarios = list(scenarios or task["scenarios"])
        bad += [f"scenario {s} not in task {task['scenarios']}" for s in scenarios if s not in task["scenarios"]]
        norm, gate_bad = family.check_gates(config, tier, task)
        bad += trial.check_edits(edits)
        bundle, bundle_bad = family.check_candidate(task, bundle_sql, policy_py)
        bad += bundle_bad
        if bad or gate_bad:
            raise GateError(bad + gate_bad)  # free: nothing ran
        bundle_path, bsha = self._bundle_file(bundle)
        spec = family.bench_spec(task, norm, tier, scenarios, fidelity_s, self._dev_seed(),
                                 task["warmup_s"], check_invariants=False, edits=edits, bundle_path=bundle_path)
        tier_spec = family.TIER_SPECS[tier]
        hold = self.prices.verify_cost(tier_spec, family.LOADGEN_SPEC, spec["timeout_s"])

        def paid_trial(first: bool):
            """One trial, charged: hold its worst case, run, settle the actual (verify_modes may call this again)."""
            try:
                h = self.run.budget.reserve(hold)
            except BudgetExhausted:
                if first:
                    raise  # -> 402, nothing ran
                return None
            try:
                o = verify_modes._safe(self.bench, spec)
            except BaseException:
                h.settle(hold)  # unknown duration: charge the full hold, never under-meter
                raise
            h.settle(self.prices.verify_cost(tier_spec, family.LOADGEN_SPEC,
                                             min(float(o.get("machine_seconds", spec["timeout_s"])), spec["timeout_s"])))
            return o

        verify_id = new_id("ver")
        t0 = time.time()
        out, vm = verify_modes.run(self.bench, spec, self.verify_mode, self._best_score,
                                   lambda o: self._view_score(o, tier, scenarios), paid_trial)
        machine_s = vm["machine_seconds"]  # all trials of this verify (each already charged in paid_trial)
        usd = self.prices.verify_cost(tier_spec, family.LOADGEN_SPEC, machine_s)
        results = {sid: {**st, "E_dev": family.efficiency(st, tier, self.prices),
                         "score": family.norm_score(st, tier, task, self.prices)}
                   for sid, st in out.get("scenarios", {}).items()}
        chash = family.config_hash(norm, tier, edits, bsha)
        self.run.ledger.append("verify", usd, machine_s, "machine_s", tier=tier, fidelity_s=fidelity_s,
                               scenarios=scenarios, config_hash=chash, verify_id=verify_id,
                               verify_mode=self.verify_mode, n_trials=vm["n_trials"])
        resp = {"verify_id": verify_id, "config_hash": chash, "tier": tier, "fidelity_s": fidelity_s,
                **({"bundle_sha": bsha} if bsha else {}),
                "scenarios_run": scenarios, "ok": out.get("ok", False), "results": results,
                "errors": [e[-500:] for e in out.get("errors", [])[:5]], "machine_seconds": machine_s,
                "usd_charged": usd, "budget": self.run.budget.snapshot()}
        if "trials" in out:
            resp.update(trial.loop_view_fields(out, scenarios))
        elif out.get("schema") == "allocbench.verify_run/1":
            resp.update(trial.run_view_fields(out, scenarios, {s: r["score"] for s, r in results.items()}))
            resp["errors"] = [e[-500:] for e in out.get("errors", [])[:5]]
        self.verify_log.append({
            "verify_id": verify_id, "t_wall": t0, "wall_s": time.time() - t0, "config": config,
            "config_norm": norm, "config_hash": chash, "tier": tier, "scenarios": scenarios,
            "fidelity_s": fidelity_s, "ok": out.get("ok", False), "results": results,
            "errors": out.get("errors", [])[:5], "machine_seconds": machine_s, "usd": usd,
            "spent_after": self.run.budget.spent, "edits": edits, "bundle_sha": bsha,
            "verify_mode": {k: vm[k] for k in ("verify_mode", "n_trials", "trial_scores", "trial_machine_seconds",
                                               "confirmation_skipped", "short")},
            "default_bundle": bundle_sql is None and policy_py is None and bsha is not None,
            "view": {k: resp.get(k) for k in ("status", "score", "passed", "gates_failed", "slos_failed", "summary")},
            **({"trials": out["trials"]} if "trials" in out else {}),  # harness-only: full trial results
            **({"run": {k: v for k, v in out.items() if k != "scenarios"}}
               if out.get("schema") == "allocbench.verify_run/1" else {}),
        })
        s = vm["trial_scores"][vm["chosen"]]
        if s is not None:
            self._best_score = s if self._best_score is None else max(self._best_score, s)
        return resp

    def _view_score(self, out: dict, tier: str, scenarios: list[str]) -> float:
        """The 0..1 score the loop would see for this run output (0 when gates failed / not complete)."""
        scores = {sid: family.norm_score(st, tier, self.task, self.prices) for sid, st in out.get("scenarios", {}).items()}
        if out.get("schema") == "allocbench.verify_run/1":
            return trial.run_view_fields(out, scenarios, scores)["score"]
        return sum(scores.values()) / len(scores) if scores and out.get("ok", True) else 0.0

    def submit(self, config: dict, tier: str, edits: list | None = None, bundle_sql: str | None = None,
               policy_py: str | None = None) -> dict:
        norm, bad = family.check_gates(config, tier, self.task)
        bad += trial.check_edits(edits)
        bundle, bundle_bad = family.check_candidate(self.task, bundle_sql, policy_py)
        bad += bundle_bad
        bundle_path, bsha = self._bundle_file(bundle) if not bundle_bad else (None, None)
        rec = {"incumbent_id": new_id("inc"), "t_wall": time.time(), "run_id": self.run.run_id,
               "cost_at_submit": self.run.budget.spent, "config": config, "config_norm": norm, "tier": tier,
               "edits": edits, "bundle_path": bundle_path, "bundle_sha": bsha,
               "config_hash": family.config_hash(norm, tier, edits, bsha), "gate_violations": bad}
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

    def evaluate_config(self, task: dict, config_norm: dict, tier: str, edits: list | None = None,
                        bundle_path: str | None = None) -> dict:
        if bundle_path is None:  # e.g. default_E: the card's default bundle / policy (None for knob tasks)
            bundle_path = family.default_candidate_path(task)
        he = task["hidden_eval"]
        per_s, machine_s = {}, 0.0
        for sid in task["scenarios"]:
            reps = []
            specs = [family.bench_spec(task, config_norm, tier, [sid], he["duration_s"],
                                       family.hidden_seed(task, sid, r, self.salt), task["warmup_s"],
                                       check_invariants=True, edits=edits, bundle_path=bundle_path)
                     for r in range(he["repeats"])]
            with ThreadPoolExecutor(max_workers=len(specs)) as ex:  # repeats are independent trials
                outs = list(ex.map(self.bench.run, specs))
            for out in outs:
                machine_s += float(out.get("machine_seconds", 0))
                st = out.get("scenarios", {}).get(sid)
                infra = out.get("status") == "infra_error"  # runner fault: not the candidate's score
                if st is None:
                    reps.append({"E": 0.0, "score": 0.0, "stats": None, "invariant_ok": False,
                                 "errors": out.get("errors"), "status": out.get("status"), "infra": infra})
                else:
                    reps.append({"E": family.efficiency(st, tier, self.prices), "stats": st,
                                 "resources": trial.resource_view(out), "diagnostics": trial.diagnostics_view(out),
                                 "design": trial.design_view(out),
                                 "score": family.norm_score(st, tier, task, self.prices),
                                 "invariant_ok": bool((out.get("invariant") or {}).get("ok")), "infra": infra})
            Es = [x["E"] for x in reps]
            med = sorted(reps, key=lambda x: x["E"])[len(reps) // 2]  # median repeat (README aggregate: median)
            per_s[sid] = {"E": statistics.median(Es), "E_repeats": Es, "stats": med["stats"],
                          "resources": med.get("resources"), "diagnostics": med.get("diagnostics"),
                          "design": med.get("design"), "errors": med.get("errors"),
                          "status": med.get("status"),
                          "score": statistics.median(x["score"] for x in reps),
                          "invariant_ok": all(x["invariant_ok"] for x in reps),
                          "infra_error": any(x["infra"] for x in reps)}
        return {"scenarios": per_s, "machine_seconds": machine_s}

    def score(self, task: dict, ev: dict) -> dict:
        """Gates G1/G5 + q from frozen references (None while the task is uncalibrated)."""
        failures = []
        for sid, s in ev["scenarios"].items():
            if s["stats"] is None:  # nothing measured: say why (e.g. the bundle failed to load), not G1/G5
                err = (s.get("errors") or ["no measurement"])[0]
                failures.append(f"{s.get('status') or 'failed'} in {sid}: {err[:160]}")
                continue
            if not s["invariant_ok"]:
                failures.append(f"G1: correctness invariant failed in {sid}")
            if s["stats"]["error_rate"] > 0.001:
                failures.append(f"G5: error rate above 0.1% in {sid}")
        ref = task.get("reference") or {}
        q_s = {}
        for sid, s in ev["scenarios"].items():
            ed, er = (ref.get("E_default") or {}).get(sid), (ref.get("E_ref") or {}).get(sid)
            q_s[sid] = None if ed is None or er is None or er == ed else min(1.0, max(0.0, (s["E"] - ed) / (er - ed)))
        q = None if any(v is None for v in q_s.values()) else sum(q_s.values()) / len(q_s)
        if failures:
            q = 0.0
        infra = any(s.get("infra_error") for s in ev["scenarios"].values())
        scores = [s.get("score", 0.0) for s in ev["scenarios"].values()]
        score = None if infra else (0.0 if failures else sum(scores) / len(scores))
        return {"q_s": q_s, "q": q, "gate_failures": failures, "score": score, "infra_error": infra,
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
                ev = self.evaluate_config(run.task, rec["config_norm"], rec["tier"], rec.get("edits"),
                                          rec.get("bundle_path"))
                row = {**self.score(run.task, ev), "hidden_machine_seconds": ev["machine_seconds"],
                       "scenarios": ev["scenarios"]}
            run.incumbents_log.append({**rec, "hidden": "done", **row})
        except Exception as e:
            run.incumbents_log.append({**rec, "hidden": "error", "q": None, "error": f"{type(e).__name__}: {e}"})

    def drain(self, run_id: str, timeout: float | None = None) -> None:
        with self._lock:
            futs = list(self.pending.get(run_id, []))
        wait(futs, timeout=timeout)
