"""Runs: task runs (a loop tunes one task) and improver runs (an RSI generation).

Phase (task | meta) and the budget chain come from here, never from the loop.
"""
from __future__ import annotations

import importlib
import json
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from envs.postgres import family
from harness.env_service import EnvService, HiddenEvaluator
from harness.fitness import default_fitness, score_fitness
from harness.ledger import Budget, JsonlLog, Ledger, new_id
from harness.summary import _read, spend, summarize

# Loop registry: how to start a loop's task process and its improver process.
LOOPS = {
    "adas": {
        "task_module": "loops.adas.run_loop",
        "improver_module": "loops.adas.search",
        "validate": "loops.adas.validate:validate_forward_code",
    },
    "dgm": {  # agent = one module with forward (tuner) + improve (self-modifier); outer loop in harness/dgm.py
        "task_module": "loops.dgm.run_tuner",
        "improver_module": "loops.dgm.self_improve",
        "validate": "loops.dgm.validate:validate_agent_code",
    },
}


class RunClosed(Exception):
    """The run is being closed out; no new charges are accepted."""


def _validator(loop: str):
    mod, fn = LOOPS[loop]["validate"].split(":")
    return getattr(importlib.import_module(mod), fn)


@dataclass
class RunState:
    run_id: str
    kind: str              # task | improver
    phase: str             # task | meta
    loop: str
    dir: Path
    budget: Budget
    ledger: Ledger
    key: str
    seed: int
    task: dict | None = None
    parent: "RunState | None" = None
    loop_code: str | None = None
    args: dict = field(default_factory=dict)
    env: EnvService | None = None
    incumbents_log: JsonlLog | None = None
    submits: list = field(default_factory=list)
    n_hidden: int = 0
    status: str = "created"
    exit_code: int | None = None
    t_start: float = 0.0
    t_end: float = 0.0
    handle: object = None
    # close-out: requests in flight are tracked so summaries never miss a late charge
    inflight: int = 0
    cv: threading.Condition = field(default_factory=threading.Condition)
    # improver only
    meta_jobs: dict = field(default_factory=dict)
    meta_threads: list = field(default_factory=list)
    cancelled: bool = False
    n_candidates: int = 0
    archive_log: JsonlLog | None = None
    result: dict | None = None
    children: list = field(default_factory=list)

    closing: bool = False

    @contextmanager
    def track(self):
        with self.cv:
            if self.closing:
                raise RunClosed(self.run_id)
            self.inflight += 1
        try:
            yield
        finally:
            with self.cv:
                self.inflight -= 1
                self.cv.notify_all()

    def wait_idle(self, timeout: float) -> bool:
        with self.cv:
            return self.cv.wait_for(lambda: self.inflight == 0, timeout=timeout)


class Orchestrator:
    def __init__(self, runs_root: Path, prices, bench, launcher, hidden_salt: str,
                 hidden_workers: int = 4, run_timeout_s: float = 4 * 3600, improver_timeout_s: float = 48 * 3600,
                 close_grace_s: float = 600, loop_env: dict | None = None, fitness_fn=default_fitness):
        self.runs_root = Path(runs_root)
        self.prices, self.bench, self.launcher = prices, bench, launcher
        self.hidden = HiddenEvaluator(bench, prices, hidden_salt, hidden_workers)
        self.run_timeout_s = run_timeout_s
        self.improver_timeout_s = improver_timeout_s
        self.close_grace_s = close_grace_s
        self.loop_env = loop_env or {}
        self.fitness_fn = fitness_fn
        self.runs: dict[str, RunState] = {}
        self.by_key: dict[str, str] = {}
        self.gateway_url: str | None = None
        self._lock = threading.Lock()
        self._default_E: dict[str, float] = {}
        self.task_overrides: dict = {}

    # ---- run creation ------------------------------------------------------
    def _register(self, run: RunState) -> RunState:
        with self._lock:
            self.runs[run.run_id] = run
            self.by_key[run.key] = run.run_id
        return run

    def load_task(self, task_id: str) -> dict:
        """Task card with self.task_overrides deep-merged in (e.g. --smoke shortens hidden evals)."""
        def merge(a, b):
            return {**a, **{k: merge(a[k], v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v
                            for k, v in b.items()}}
        task = family.load_task(task_id)
        return merge(task, self.task_overrides) if self.task_overrides else task

    def run_for_key(self, key: str) -> RunState | None:
        rid = self.by_key.get(key)
        return self.runs.get(rid) if rid else None

    @staticmethod
    def _fresh_dir(d: Path, run_id: str) -> Path:
        if d.exists() and any(d.iterdir()):
            d = d / run_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def create_task_run(self, loop: str, code: str, task_id: str, seed: int = 0, phase: str = "task",
                        parent: RunState | None = None, budget_usd: float | None = None,
                        run_dir: Path | None = None, args: dict | None = None) -> RunState:
        problems = _validator(loop)(code)
        if problems:
            raise ValueError("invalid loop code: " + "; ".join(problems))
        task = self.load_task(task_id)
        if phase == "meta" and task.get("split") != "train":
            raise ValueError(f"{task_id} is split={task.get('split')!r}: the improver may only use train tasks")
        run_id = new_id("run")
        limit = task["budget_usd"] if budget_usd is None else budget_usd
        d = self._fresh_dir(run_dir or self.runs_root / loop / task_id / self.prices.regime / f"seed{seed}", run_id)
        run = RunState(
            run_id=run_id, kind="task", phase=phase, loop=loop, dir=d,
            budget=Budget(limit, parent=parent.budget if parent else None, name=run_id),
            ledger=Ledger(d / "ledger.jsonl", run_id, parent.run_id if parent else None, phase),
            key=secrets.token_urlsafe(24), seed=seed, task=task, parent=parent, loop_code=code,
            args=args or {},
        )
        run.incumbents_log = JsonlLog(d / "incumbents.jsonl")
        run.env = EnvService(run, self.bench, self.hidden, self.prices,
                             verify_mode=getattr(self, "verify_mode", "current"))
        (d / "loop_code.py").write_text(code)
        self._write_meta(run)
        return self._register(run)

    def create_improver_run(self, loop: str, train_tasks: list[str], meta_budget_usd: float, seed: int = 0,
                            args: dict | None = None, run_dir: Path | None = None) -> RunState:
        not_train = [t for t in train_tasks if family.load_task(t).get("split") != "train"]
        if not_train:
            raise ValueError(f"improver train tasks must have split=train: {not_train}")
        run_id = new_id("imp")
        d = self._fresh_dir(run_dir or self.runs_root / loop / "improver" / self.prices.regime / f"seed{seed}", run_id)
        run = RunState(
            run_id=run_id, kind="improver", phase="meta", loop=loop, dir=d,
            budget=Budget(meta_budget_usd, name=run_id),
            ledger=Ledger(d / "ledger.jsonl", run_id, None, "meta"),
            key=secrets.token_urlsafe(24), seed=seed, args={"train_tasks": train_tasks, **(args or {})},
        )
        run.archive_log = JsonlLog(d / "archive.jsonl")
        self._write_meta(run)
        return self._register(run)

    def create_selfimprove_run(self, root: RunState, args: dict, budget_usd: float, run_dir: Path) -> RunState:
        """One DGM self-improve step: a meta-phase improver run whose spend is chained to the DGM root budget."""
        run_id = new_id("sim")
        d = self._fresh_dir(run_dir, run_id)
        run = RunState(
            run_id=run_id, kind="improver", phase="meta", loop=root.loop, dir=d,
            budget=Budget(budget_usd, parent=root.budget, name=run_id),
            ledger=Ledger(d / "ledger.jsonl", run_id, root.run_id, "meta"),
            key=secrets.token_urlsafe(24), seed=root.seed, args=args, parent=root,
        )
        run.archive_log = JsonlLog(d / "archive.jsonl")
        self._write_meta(run)
        return self._register(run)

    def _write_meta(self, run: RunState) -> None:
        (run.dir / "run.json").write_text(json.dumps({
            "run_id": run.run_id, "kind": run.kind, "phase": run.phase, "loop": run.loop, "seed": run.seed,
            "task_id": run.task["id"] if run.task else None, "parent_id": run.parent.run_id if run.parent else None,
            "budget_usd": run.budget.limit, "regime": self.prices.regime, "price_sheet": self.prices.frozen_on,
            "args": run.args,
        }, indent=2))

    # ---- lifecycle ---------------------------------------------------------
    def launch(self, run: RunState) -> None:
        if not self.gateway_url:
            raise RuntimeError("gateway not started")
        module = LOOPS[run.loop]["task_module" if run.kind == "task" else "improver_module"]
        env = {"ALLOCBENCH_GATEWAY_URL": self.gateway_url, "ALLOCBENCH_RUN_KEY": run.key, **self.loop_env}
        run.t_start = time.time()
        run.status = "running"
        run.handle = self.launcher.start(module, env, run.dir / "loop.log")

    def finish(self, run: RunState, timeout: float | None = None) -> dict:
        default = self.run_timeout_s if run.kind == "task" else self.improver_timeout_s
        rc = run.handle.wait(timeout or default)
        if rc is None:
            run.handle.kill()
            run.status = "timeout"
        else:
            run.status, run.exit_code = "exited", rc
        run.t_end = time.time()
        # Close-out order matters: no new calls, stop spawned work, let in-flight charges land, then summarize.
        with run.cv:
            run.closing = True
        with self._lock:
            self.by_key.pop(run.key, None)
        if run.kind == "improver":
            run.cancelled = True
            for cid in list(run.children):
                child = self.runs[cid]
                if child.status == "running" and child.handle is not None:
                    child.handle.kill()
            for t in list(run.meta_threads):
                t.join(timeout=self.close_grace_s)
        if not run.wait_idle(self.close_grace_s):
            run.status += "+inflight_at_close"
        if run.kind == "task":
            self.hidden.drain(run.run_id)
            out = summarize(run.dir, run.task, run.budget.limit, meta=self._meta(run))
        else:
            out = self._improver_summary(run)
        run.ledger.close()
        return out

    def _meta(self, run: RunState) -> dict:
        return {"run_id": run.run_id, "kind": run.kind, "phase": run.phase, "loop": run.loop,
                "parent_id": run.parent.run_id if run.parent else None, "seed": run.seed,
                "regime": self.prices.regime, "status": run.status, "exit_code": run.exit_code,
                "wall_s": run.t_end - run.t_start}

    def run_task(self, loop: str, code: str, task_id: str, **kw) -> dict:
        run = self.create_task_run(loop, code, task_id, **kw)
        self.launch(run)
        return self.finish(run)

    def run_improver(self, loop: str, train_tasks: list[str], meta_budget_usd: float, **kw) -> dict:
        run = self.create_improver_run(loop, train_tasks, meta_budget_usd, **kw)
        self.launch(run)
        return self.finish(run)

    # ---- meta (improver) -----------------------------------------------------
    def meta_evaluate(self, parent: RunState, code: str, name: str) -> str:
        job_id = new_id("job")
        problems = _validator(parent.loop)(code)
        if problems:  # free static check: nothing launched, nothing charged
            parent.meta_jobs[job_id] = {"status": "error", "error": "invalid code: " + "; ".join(problems),
                                        "charged": False}
            return job_id
        if parent.budget.remaining() <= 0:
            parent.meta_jobs[job_id] = {"status": "error", "error": "meta budget exhausted",
                                        "budget_exhausted": True, "charged": False}
            return job_id
        with self._lock:
            parent.n_candidates += 1
            k = parent.n_candidates
        parent.meta_jobs[job_id] = {"status": "running", "candidate": k}
        t = threading.Thread(target=self._meta_job, args=(parent, job_id, k, code, name), daemon=True)
        parent.meta_threads.append(t)
        t.start()
        return job_id

    def _meta_job(self, parent: RunState, job_id: str, k: int, code: str, name: str) -> None:
        tasks = parent.args["train_tasks"]

        def one(task_id):
            if parent.cancelled:
                raise RuntimeError("improver run finished; candidate evaluation cancelled")
            child = self.create_task_run(parent.loop, code, task_id, seed=parent.seed, phase="meta", parent=parent,
                                         run_dir=parent.dir / "candidates" / f"{k:03d}" / task_id,
                                         budget_usd=parent.args.get("child_budget_usd"),
                                         args=parent.args.get("child_args"))
            parent.children.append(child.run_id)
            self.launch(child)
            if parent.cancelled:  # parent finished between create and launch
                child.handle.kill()
            return self.finish(child)

        try:
            with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
                summaries = list(ex.map(one, tasks))
            fit = (score_fitness if parent.loop == "dgm" else self.fitness_fn)(summaries, self.default_E)
            per_task = [{"task_id": s["task_id"], "status": s["status"], "exit_code": s["exit_code"],
                         "spent_usd": s["layer2"]["total_usd"], "final": s["final"]} for s in summaries]
            job = {"status": "done", "candidate": k, "name": name, **fit, "runs": per_task,
                   "meta_budget": parent.budget.snapshot()}
        except Exception as e:
            job = {"status": "error", "candidate": k, "error": f"{type(e).__name__}: {e}",
                   "meta_budget": parent.budget.snapshot()}
        parent.archive_log.append({"t_wall": time.time(), "candidate": k, "name": name, "code": code,
                                   **{x: job.get(x) for x in ("status", "fitness", "basis", "per_task", "error")},
                                   "meta_spent_after": parent.budget.spent})
        parent.meta_jobs[job_id] = job

    def default_E(self, task_id: str) -> float:
        """Hidden E of the stock config on the default tier (harness-paid; cached)."""
        with self._lock:
            if task_id in self._default_E:
                return self._default_E[task_id]
        task = self.load_task(task_id)
        ev = self.hidden.evaluate_config(task, {}, task["default_tier"])
        sc = self.hidden.score(task, ev)
        cal = self.runs_root / "_calibration"
        cal.mkdir(parents=True, exist_ok=True)
        (cal / f"{task_id}_default.json").write_text(json.dumps({**sc, "machine_seconds": ev["machine_seconds"]},
                                                                indent=2, default=str))
        with self._lock:
            self._default_E[task_id] = sc["E_mean"]
        return sc["E_mean"]

    def _improver_summary(self, run: RunState) -> dict:
        own = spend(_read(run.dir / "ledger.jsonl"))
        child_rows = []
        for p in sorted((run.dir / "candidates").rglob("ledger.jsonl")):
            child_rows += _read(p)
        children = spend(child_rows)
        archive = _read(run.dir / "archive.jsonl")
        result = run.result
        if result is None:  # improver never declared loop_{g+1}: take best archived candidate
            done = [a for a in archive if a.get("fitness") is not None]
            if done:
                best = max(done, key=lambda a: a["fitness"])
                result = {"code": best["code"], "name": best["name"], "fitness": best["fitness"],
                          "chosen_by": "harness_argmax"}
        if result and isinstance(result.get("code"), str):
            (run.dir / "result_loop.py").write_text(result["code"])
        out = {
            **self._meta(run), "train_tasks": run.args["train_tasks"], "meta_budget_usd": run.budget.limit,
            "meta_spend_usd": {"improver_llm": own["total_usd"], "candidate_runs": children["total_usd"],
                               "total": own["total_usd"] + children["total_usd"]},
            "improver_layer2": own, "candidate_runs_layer2": children,
            "n_candidates": run.n_candidates,
            "archive": [{k: a.get(k) for k in ("candidate", "name", "status", "fitness", "basis", "meta_spent_after")}
                        for a in archive],
            "result": {k: v for k, v in (result or {}).items() if k != "code"} or None,
        }
        (run.dir / "summary.json").write_text(json.dumps(out, indent=2, default=str))
        return out
