"""DGM outer loop on the AllocBench harness (trusted side; never self-modified).

Ported from the Darwin Gödel Machine `DGM_outer.py` (Apache-2.0; see loops/dgm/NOTICE.md). An archive entry is
one agent module (tuner `forward` + self-modifier `improve`). Each generation: choose (parent, entry) pairs,
run one self-improve step per pair (fixed diagnosis -> the parent's own `improve` writes the child), evaluate the
child's `forward` on the train tasks (fitness = mean hidden 0..1 score of its final submissions), then update
the archive. All LLM and verification spend of steps and evaluations is charged to one meta budget; hidden
evaluation is paid by the harness.
"""
from __future__ import annotations

import json
import math
import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path

from envs.postgres import family
from harness.fitness import score_fitness
from harness.summary import _read, spend
from loops.dgm import prompts
from loops.dgm.seed import SEED_SOURCE
from loops.dgm.validate import validate_agent_code

LOG_CLIP_CHARS = 30_000

# Ablation: how the RSI loop evaluates each self-modified child (initial agent: always one evaluation).
#   current  one evaluation run per train task.
#   plus     a little more expensive: a child whose fitness beats its parent's gets ONE confirmation evaluation;
#            fitness = mean of the two (guards selection against lucky runs). Cost = 1 + share of improving children.
#   heavy    very expensive: every child is evaluated 3 times; fitness = mean.
META_MODES = {
    "current": {"evals": 1, "confirm_improvements": False},
    "plus": {"evals": 1, "confirm_improvements": True},
    "heavy": {"evals": 3, "confirm_improvements": False},
}


def max_evals(mode: str) -> int:
    m = META_MODES[mode]
    return m["evals"] + (1 if m["confirm_improvements"] else 0)


@dataclass
class DGMConfig:
    train_tasks: list[str]
    meta_budget_usd: float
    generations: int = 2
    selfimprove_size: int = 2              # self-improve attempts per generation (DGM --selfimprove_size)
    selfimprove_workers: int = 2
    method: str = "score_child_prop"       # random | score_prop | score_child_prop | best
    update: str = "keep_all"               # keep_all | keep_better
    noise_leeway: float = 0.1
    step_budget_usd: float = 0.5           # LLM spend cap of one diagnose + self-modify step
    child_budget_usd: float | None = None  # per train-task run; None = the task card's budget
    step_timeout_s: float = 1800           # DGM: 30 min per self-modify
    seed: int = 0
    model: str | None = None
    child_args: dict = field(default_factory=dict)
    meta_mode: str = "current"             # ablation: META_MODES
    verify_mode: str = "current"           # recorded only; the orchestrator applies it (harness/verify_modes.py)
    initial_source: str = SEED_SOURCE


def sigmoid_score(s: float) -> float:
    return 1 / (1 + math.exp(-10 * (s - 0.5)))


def choose_selfimproves(agents: dict[str, dict], archive: list[str], size: int, method: str,
                        rng: random.Random) -> list[tuple[str, str]]:
    """DGM choose_selfimproves: parent selection + one entry (what to diagnose) per parent."""
    cands = {a: {"score": agents[a]["fitness"], "children": 0} for a in archive if agents[a].get("fitness") is not None}
    for a in cands:
        p = agents[a].get("parent_id")
        if p in cands:
            cands[p]["children"] += 1
    if not cands:
        return []
    ids = list(cands)
    if method == "score_prop":
        w = [sigmoid_score(cands[a]["score"]) for a in ids]
        parents = rng.choices(ids, w, k=size)
    elif method == "score_child_prop":
        w = [sigmoid_score(cands[a]["score"]) / (1 + cands[a]["children"]) for a in ids]
        parents = rng.choices(ids, w, k=size)
    elif method == "best":
        best = sorted(ids, key=lambda a: cands[a]["score"], reverse=True)[:size]
        parents = best + rng.choices(best, k=size - len(best))
    else:
        parents = rng.choices(ids, k=size)
    entries = []
    for p in parents:
        per = agents[p]["per_task"]
        if sum(not t["submitted"] for t in per) >= 0.1 * len(per) and rng.random() < 0.25:
            entries.append((p, "no_submission"))
            continue
        if rng.random() < 0.25:
            entries.append((p, "measurement_noise"))
            continue
        scored = [t for t in per if t["score"] is not None]
        if not scored:
            continue
        unsolved = [t["task_id"] for t in scored if t["score"] < 0.999] or [t["task_id"] for t in scored]
        entries.append((p, rng.choice(unsolved)))
    return entries


def update_archive(agents: dict, archive: list[str], new_ids: list[str], method: str, noise_leeway: float) -> list[str]:
    if method == "keep_better":
        base = agents["initial"]["fitness"] - noise_leeway
        return archive + [a for a in new_ids if agents[a]["fitness"] >= base]
    return archive + list(new_ids)


def _clip(text: str, n: int = LOG_CLIP_CHARS) -> str:
    return text if len(text) <= n else "<log clipped>\n" + text[-n:]


def diagnose_prompt(agent: dict, entry: str, orch) -> str:
    if entry == "no_submission":
        return prompts.diagnose_prompt_nosubmission
    if entry == "measurement_noise":
        return prompts.diagnose_prompt_noise
    t = next(x for x in agent["per_task"] if x["task_id"] == entry)
    d = Path(t["run_dir"])
    log = (d / "loop.log").read_text() if (d / "loop.log").exists() else ""
    vlines = []
    for i, v in enumerate(_read(d / "verify.jsonl"), 1):
        view = v.get("view") or {}
        vlines.append(f"#{i} tier={v['tier']} config={json.dumps(v['config'])} edits={json.dumps(v.get('edits'))} "
                      f"fidelity={v['fidelity_s']}s -> status={view.get('status')} score={view.get('score')} "
                      f"cost=${v['usd']:.4f}\n    {view.get('summary', '')}")
    hlines = []
    for r in _read(d / "incumbents.jsonl"):
        hlines.append(f"tier={r['tier']} config={json.dumps(r['config'])} edits={json.dumps(r.get('edits'))} "
                      f"submitted after ${r['cost_at_submit']:.3f} -> hidden score={r.get('score')} "
                      f"gate_failures={r.get('gate_failures')}")
    sp = t["spend"]
    spend_text = (f"thinking (LLM) ${sp['think_usd']:.4f} over {sp['llm_calls']} calls; measuring (verification) "
                  f"${sp['verify_usd']:.4f} over {len(vlines)} runs; total ${sp['total_usd']:.4f} of the "
                  f"${t['budget_usd']:.2f} budget. Final hidden score on this task: {t['score']}.")
    task_card = json.dumps(family.public_task_view(orch.load_task(entry)), indent=1, default=str)
    return prompts.task_issue_prompt + prompts.diagnose_prompt.format(
        task_card=task_card, md_log=_clip(log), verify_log="\n".join(vlines) or "(no verification runs)",
        hidden_log="\n".join(hlines) or "(nothing submitted)", spend=spend_text)


class DGM:
    def __init__(self, orch, cfg: DGMConfig, run_dir: Path | None = None):
        self.orch, self.cfg = orch, cfg
        self.rng = random.Random(cfg.seed)
        self.root = orch.create_improver_run("dgm", cfg.train_tasks, cfg.meta_budget_usd, seed=cfg.seed,
                                             args={"dgm": {k: v for k, v in asdict(cfg).items()
                                                           if k != "initial_source"}}, run_dir=run_dir)
        self.dir = self.root.dir
        self.agents: dict[str, dict] = {}
        self.archive: list[str] = []
        self.meta_log = self.dir / "dgm_metadata.jsonl"

    # ---- evaluation -------------------------------------------------------------------------------------------
    def child_args(self) -> dict:
        return {**({"model": self.cfg.model} if self.cfg.model else {}), **self.cfg.child_args}

    def evaluate(self, agent_id: str, source: str, rep: int = 0) -> dict:
        """Run the agent's forward on every train task (meta phase, charged to the root budget).
        rep > 0: an extra independent evaluation (meta_mode plus/heavy) in eval_r<rep>/ with its own dev seeds."""
        def one(task_id):
            run = self.orch.create_task_run("dgm", source, task_id, seed=self.cfg.seed + 1000 * rep, phase="meta",
                                            parent=self.root, budget_usd=self.cfg.child_budget_usd,
                                            run_dir=self.dir / "agents" / agent_id / ("eval" if rep == 0 else f"eval_r{rep}")
                                            / task_id,
                                            args=self.child_args())
            self.orch.launch(run)
            return run, self.orch.finish(run)

        with ThreadPoolExecutor(max_workers=len(self.cfg.train_tasks)) as ex:
            done = list(ex.map(one, self.cfg.train_tasks))
        fit = score_fitness([s for _, s in done])
        per_task = []
        for (run, s), v in zip(done, fit["per_task"]):
            sp = s["layer2"]
            per_task.append({"task_id": s["task_id"], "score": v, "submitted": s["final"] is not None,
                             "exit_code": s["exit_code"], "status": s["status"], "run_dir": str(run.dir),
                             "budget_usd": s["budget_usd"],
                             "spend": {"total_usd": sp["total_usd"], "llm_calls": sp["llm_calls"],
                                       "think_usd": sp["buckets_usd"]["think"] + sp["buckets_usd"]["read"],
                                       "verify_usd": sp["buckets_usd"]["verify"]}})
        crashed = all(t["exit_code"] not in (0, None) for t in per_task)
        return {"fitness": fit["fitness"], "per_task": per_task, "infra_error_tasks": fit["infra_error_tasks"],
                "compiled": not crashed and fit["fitness"] is not None}

    def evaluate_child(self, agent_id: str, source: str, parent_fitness: float | None) -> dict:
        """meta_mode: one, confirmed, or repeated evaluations. per_task (what diagnosis reads) = the first one."""
        m = META_MODES[self.cfg.meta_mode]
        evs = [self.evaluate(agent_id, source)]
        if m["evals"] > 1 and evs[0]["compiled"]:
            with ThreadPoolExecutor(max_workers=m["evals"] - 1) as ex:
                evs += list(ex.map(lambda r: self.evaluate(agent_id, source, rep=r), range(1, m["evals"])))
        elif (m["confirm_improvements"] and evs[0]["compiled"] and parent_fitness is not None
              and evs[0]["fitness"] > parent_fitness):
            evs.append(self.evaluate(agent_id, source, rep=1))
        fits = [e["fitness"] for e in evs if e["fitness"] is not None]
        out = dict(evs[0])
        out.update(fitness=(sum(fits) / len(fits)) if fits else None, n_evals=len(evs),
                   fitness_evals=[e["fitness"] for e in evs],
                   infra_error_tasks=sorted({t for e in evs for t in e["infra_error_tasks"]}))
        return out

    def save_agent(self, meta: dict, source: str | None) -> None:
        d = self.dir / "agents" / meta["agent_id"]
        d.mkdir(parents=True, exist_ok=True)
        if source:
            (d / "agent.py").write_text(source)
        (d / "metadata.json").write_text(json.dumps(meta, indent=2, default=str))
        self.agents[meta["agent_id"]] = meta

    # ---- one self-improve step (DGM self_improve) ----------------------------------------------------------------
    def self_improve(self, parent_id: str, entry: str, child_id: str, gen: int) -> dict:
        parent = self.agents[parent_id]
        parent_src = (self.dir / "agents" / parent_id / "agent.py").read_text()
        args = {"train_tasks": self.cfg.train_tasks, "parent_id": parent_id, "child_id": child_id, "entry": entry,
                "parent_source": parent_src,
                "diagnose_system": prompts.agent_summary + prompts.diagnose_system_message.format(code=parent_src),
                "diagnose_prompt": diagnose_prompt(parent, entry, self.orch),
                "child_budget_usd": self.cfg.child_budget_usd, "child_args": self.child_args(),
                **({"model": self.cfg.model} if self.cfg.model else {}),
                "max_tokens": max(16384, self.cfg.child_args.get("max_tokens", 0)),
                **({"extra_body": self.cfg.child_args["extra_body"]} if self.cfg.child_args.get("extra_body") else {})}
        step = self.orch.create_selfimprove_run(self.root, args, self.cfg.step_budget_usd,
                                                self.dir / "agents" / child_id / "step")
        self.orch.launch(step)
        out = self.orch.finish(step, timeout=self.cfg.step_timeout_s)
        res = step.result or {}
        meta = {"agent_id": child_id, "parent_id": parent_id, "generation": gen, "entry": entry,
                "step_status": out["status"], "step_exit_code": out["exit_code"],
                "step_llm_usd": out["meta_spend_usd"]["total"], "diagnosis": res.get("diagnosis"),
                "problem_statement": res.get("problem_statement"), "fitness": None, "per_task": [],
                "compiled": False}
        source = res.get("code")
        problems = validate_agent_code(source)
        if problems:
            meta.update(status="invalid", problems=problems or [res.get("error", "no result")])
            self.save_agent(meta, source if isinstance(source, str) else None)
            return meta
        self.save_agent(meta, source)  # written before evaluation so a crash still leaves the source
        meta.update(self.evaluate_child(child_id, source, parent.get("fitness")))
        meta["status"] = "evaluated" if meta["compiled"] else "failed_eval"
        self.save_agent(meta, source)
        return meta

    # ---- outer loop -------------------------------------------------------------------------------------------
    def per_child_usd(self) -> float:
        per_task = [self.cfg.child_budget_usd or self.orch.load_task(t)["budget_usd"] for t in self.cfg.train_tasks]
        return self.cfg.step_budget_usd + sum(per_task) * max_evals(self.cfg.meta_mode)

    def run(self) -> dict:
        t0 = time.time()
        init = {"agent_id": "initial", "parent_id": None, "generation": 0, "entry": None}
        self.save_agent(init, self.cfg.initial_source)
        init.update(self.evaluate("initial", self.cfg.initial_source), status="evaluated")
        self.save_agent(init, self.cfg.initial_source)
        if init["fitness"] is None:
            return self.finish(t0, stop="initial agent could not be evaluated")
        self.archive = ["initial"]
        stop = "max_generations"
        for gen in range(1, self.cfg.generations + 1):
            affordable = int(self.root.budget.remaining() // self.per_child_usd())
            size = min(self.cfg.selfimprove_size, affordable)
            if size <= 0:
                stop = f"meta budget cannot cover a child (${self.per_child_usd():.2f} each)"
                break
            entries = choose_selfimproves(self.agents, self.archive, size, self.cfg.method, self.rng)
            ids = [f"g{gen}_{i}" for i in range(len(entries))]
            children = []
            with ThreadPoolExecutor(max_workers=self.cfg.selfimprove_workers) as ex:
                futs = {ex.submit(self.self_improve, p, e, cid, gen): cid for (p, e), cid in zip(entries, ids)}
                for f in as_completed(futs):
                    try:
                        children.append(f.result())
                    except Exception as e:  # record it; one failed step must not end the run
                        self.save_agent({"agent_id": futs[f], "generation": gen, "status": "step_error",
                                         "error": f"{type(e).__name__}: {e}", "fitness": None, "per_task": []}, None)
            compiled = [c["agent_id"] for c in sorted(children, key=lambda c: c["agent_id"]) if c.get("compiled")]
            self.archive = update_archive(self.agents, self.archive, compiled, self.cfg.update, self.cfg.noise_leeway)
            with open(self.meta_log, "a") as f:
                f.write(json.dumps({"generation": gen, "selfimprove_entries": entries, "children": ids,
                                    "children_compiled": compiled, "archive": self.archive,
                                    "meta_spent_usd": self.root.budget.spent}) + "\n")
        return self.finish(t0, stop)

    def finish(self, t0: float, stop: str) -> dict:
        with self.orch._lock:
            self.orch.by_key.pop(self.root.key, None)
        steps, evals = [], []
        for p in self.dir.rglob("ledger.jsonl"):
            (steps if "step" in p.parts else evals).extend(_read(p))
        scored = [a for a in self.archive if self.agents[a].get("fitness") is not None]
        best = max(scored, key=lambda a: self.agents[a]["fitness"]) if scored else None
        out = {
            "run_id": self.root.run_id, "dir": str(self.dir), "stop": stop, "wall_s": time.time() - t0,
            "train_tasks": self.cfg.train_tasks, "meta_budget_usd": self.cfg.meta_budget_usd,
            "meta_mode": self.cfg.meta_mode, "verify_mode": self.cfg.verify_mode, "seed": self.cfg.seed,
            "meta_spent_usd": self.root.budget.spent,
            "spend": {"selfimprove_steps": spend(steps), "agent_evaluations": spend(evals)},
            "archive": self.archive, "best": best,
            "agents": [{k: a.get(k) for k in ("agent_id", "parent_id", "generation", "entry", "status", "fitness",
                                              "compiled", "step_llm_usd", "n_evals", "fitness_evals")}
                       | {"scores": {t["task_id"]: t["score"] for t in a.get("per_task", [])}}
                       for a in self.agents.values()],
        }
        if best:
            (self.dir / "best_agent.py").write_text((self.dir / "agents" / best / "agent.py").read_text())
        (self.dir / "summary.json").write_text(json.dumps(out, indent=2, default=str))
        self.root.ledger.close()
        return out
