"""Ablation grid: can the benchmark detect a costlier VERIFICATION or META-IMPROVEMENT mechanism in the RSI loop?

Arms (harness side only; the benchmark's verifier code is untouched):
  verify-{current,plus,heavy}  harness/verify_modes.py. One tuning run of the fixed seed agent (DGM generations=0).
                               verify-current is NOT run separately: it is the initial-agent evaluation inside the
                               meta-current DGM run of the same (task, seed): identical protocol.
  meta-{current,plus,heavy}    harness/dgm.py META_MODES. A DGM run (fixed meta budget) with verify current.

Everything else is identical across arms: model, budgets, seeds, hidden protocol, calibration.

  python -m analysis.ablation plan    --out runs/ablation [grid flags]        -> cells + real-$ estimate
  python -m analysis.ablation prepare --out runs/ablation [grid flags]        -> _calibration/<task>.json + .noise.json
  python -m analysis.ablation run     --out runs/ablation [grid flags] --parallel 6
  python -m analysis.ablation collect --out runs/ablation        -> ablation.json, ablation.md
  python -m analysis.ablation plot    --out runs/ablation        -> ablation.png / .svg (analysis/ablation_figure.py)
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import statistics
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from harness.prices import DEFAULT_SHEET, PriceSheet  # noqa: E402
from harness.summary import _read, anytime_A, spend  # noqa: E402

MODES = ("current", "plus", "heavy")


def cells(args) -> list[dict]:
    out = []
    for task in args.tasks.split(","):
        for seed in [int(s) for s in args.seeds.split(",")]:
            for m in MODES:
                out.append({"kind": "meta", "mode": m, "task": task, "seed": seed})
            for m in ("plus", "heavy"):
                out.append({"kind": "verify", "mode": m, "task": task, "seed": seed})
    return out


def cell_dir(out: Path, c: dict) -> Path:
    return out / "cells" / f"{c['kind']}-{c['mode']}" / c["task"] / f"seed{c['seed']}"


def cell_cmd(args, c: dict) -> list[str]:
    gens = args.generations if c["kind"] == "meta" else 0
    meta_budget = args.meta_budget if c["kind"] == "meta" else args.child_budget + 1e-6
    cmd = [sys.executable, "-m", "harness.cli", "dgm", "--bench", args.bench, "--launcher", args.launcher,
           "--runs", str(cell_dir(Path(args.out), c)), "--model", args.model, "--max-tokens", str(args.max_tokens),
           "--train", c["task"], "--meta-budget", f"{meta_budget:.6f}", "--generations", str(gens),
           "--selfimprove-size", "1", "--child-budget", str(args.child_budget), "--step-budget", str(args.step_budget),
           "--seed", str(c["seed"]), "--run-timeout-s", str(args.run_timeout_s),
           "--hidden-eval", args.hidden_eval,
           "--verify-mode", c["mode"] if c["kind"] == "verify" else "current",
           "--meta-mode", c["mode"] if c["kind"] == "meta" else "current"]
    if args.reasoning_max_tokens:
        cmd += ["--reasoning-max-tokens", str(args.reasoning_max_tokens)]
    if args.fake_llm:
        cmd += ["--fake-llm"]
    return cmd


def dgm_dir(d: Path) -> Path | None:
    hits = sorted(d.glob("**/summary.json"), key=lambda p: p.stat().st_mtime)
    hits = [h for h in hits if (h.parent / "agents").is_dir()]
    return hits[-1].parent if hits else None


# ---- cost estimate ------------------------------------------------------------------------------------------------
def plan(args) -> dict:
    cs = cells(args)
    hidden = json.loads(args.hidden_eval)
    n_meta = sum(c["kind"] == "meta" for c in cs)
    n_ver = len(cs) - n_meta
    # metered (simulated) $: each tuning run spends ~its budget; a DGM run spends ~its meta budget
    metered = n_meta * args.meta_budget + n_ver * args.child_budget
    # real $ (measured on the 2026-12-05 qwen run): LLM ~21% of metered spend at list price; verification on
    # Modal ~ metered verify $ / prod_scale x 2 (spare cores + VM boot); hidden evals (harness-paid) per trial:
    # ~2 physical cores + 6 GiB for duration + ~90 s setup/settle/grading.
    prices = PriceSheet.load(DEFAULT_SHEET, "R1")
    m = prices.machine
    trial_usd = (2 * m["cpu_core_per_sec"] + 6 * m["mem_gib_per_sec"]) * (hidden["duration_s"] + 90)
    tuning_runs = n_ver + n_meta * (1 + args.generations * 1.5)
    hidden_trials = tuning_runs * hidden.get("max_per_run", 3) * hidden.get("repeats", 3)
    real = 0.21 * metered + 0.79 * metered / prices.prod_scale * 2 + hidden_trials * trial_usd
    return {"cells": len(cs), "meta_cells": n_meta, "verify_cells": n_ver, "metered_usd": round(metered, 2),
            "est_real_usd": round(real, 2), "est_hidden_trials": int(hidden_trials)}


# ---- prepare: one calibration + noise check per task, shared by every arm ---------------------------------------
def prepare(args) -> None:
    """<out>/_calibration/<task>.json (E_default / E_ref for q) and <task>.noise.json, on the SAME bench as the cells."""
    out = Path(args.out)
    (out / "logs").mkdir(parents=True, exist_ok=True)
    procs = []
    for task in args.tasks.split(","):
        common = ["--bench", args.bench, "--runs", str(out), "--task", task, "--hidden-eval", args.hidden_eval]
        for name, cmd in (("calibrate", ["calibrate", *common]),
                          ("noise", ["noise", *common, "--k", str(args.noise_k), "--n-seeds", str(args.noise_k)])):
            if (out / "_calibration" / f"{task}{'' if name == 'calibrate' else '.noise'}.json").exists():
                continue
            log = open(out / "logs" / f"{name}-{task}.log", "w")
            procs.append((f"{name} {task}", subprocess.Popen([sys.executable, "-m", "harness.cli", *cmd], cwd=REPO,
                                                              stdout=log, stderr=subprocess.STDOUT,
                                                              start_new_session=True)))
    _supervise(args, [p for _, p in procs])
    for name, p in procs:
        print(f"{name}: rc={p.returncode}", flush=True)


def _supervise_kill(args, procs: list[subprocess.Popen]) -> None:
    """Kill every child process group (their loop containers get the signal via `docker run`'s proxy) and, on
    Modal, every tagged sandbox, so nothing keeps billing after an interrupt."""
    if True:
        for p in procs:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        time.sleep(10)
        for p in procs:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if args.bench.startswith("modal"):
            from envs.postgres.backends.modal_docker import terminate_all
            print(f"terminated {terminate_all()} Modal sandboxes", flush=True)
        sys.exit(130)


def _supervise(args, procs: list[subprocess.Popen]) -> None:
    signal.signal(signal.SIGINT, lambda *_: _supervise_kill(args, procs))
    signal.signal(signal.SIGTERM, lambda *_: _supervise_kill(args, procs))
    for p in procs:
        p.wait()


# ---- run --------------------------------------------------------------------------------------------------------
def run(args) -> None:
    out = Path(args.out)
    (out / "logs").mkdir(parents=True, exist_ok=True)
    (out / "grid.json").write_text(json.dumps({k: v for k, v in vars(args).items() if k != "cmd"}, indent=1))
    todo = [c for c in cells(args) if dgm_dir(cell_dir(out, c)) is None]
    print(f"{len(todo)} cells to run", flush=True)
    live: list[tuple[dict, subprocess.Popen, float]] = []
    # gateways run on THIS host (also with Modal benches), so the flock'd per-model limiter is shared by every cell
    env = dict(os.environ, PYTHONUNBUFFERED="1", ALLOCBENCH_UPSTREAM_RPM=str(args.rpm))
    everyone: list[subprocess.Popen] = []

    def stop(signum, frame):
        _supervise_kill(args, everyone)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    while todo or live:
        while todo and len(live) < args.parallel:
            c = todo.pop(0)
            name = f"{c['kind']}-{c['mode']}-{c['task']}-seed{c['seed']}"
            log = open(out / "logs" / f"{name}.log", "w")
            p = subprocess.Popen(cell_cmd(args, c), cwd=REPO, stdout=log, stderr=subprocess.STDOUT, env=env,
                                 start_new_session=True)
            everyone.append(p)
            live.append((c, p, time.time()))
            print(f"start {name}", flush=True)
        time.sleep(5)
        for item in list(live):
            c, p, t0 = item
            if p.poll() is not None:
                live.remove(item)
                ok = dgm_dir(cell_dir(out, c)) is not None
                print(f"{'done' if ok and p.returncode == 0 else 'FAILED'} {c['kind']}-{c['mode']} {c['task']} "
                      f"seed{c['seed']} rc={p.returncode} {time.time() - t0:.0f}s", flush=True)


# ---- collect ----------------------------------------------------------------------------------------------------
def task_metrics(run_dir: Path, prices) -> dict:
    """One tuning run (the seed agent on one task): cost, quality, efficiency."""
    from harness.report import task_run_report

    meta = json.loads((run_dir / "run.json").read_text())
    rep = task_run_report(run_dir, prices)
    led = _read(run_dir / "ledger.jsonl")
    inc = [r for r in _read(run_dir / "incumbents.jsonl") if r.get("hidden") == "done"]
    pts = sorted((r["cost_at_submit"], r.get("score") or 0.0) for r in inc if r.get("score") is not None)
    budget = meta["budget_usd"]
    l2, l3 = rep["layer2"], rep["layer3"]
    vrows = [r for r in led if r["kind"] == "verify"]
    total = l2["C_total"] or 0.0
    score = rep["layer1"]["score_final"]
    summ = json.loads((run_dir / "summary.json").read_text()) if (run_dir / "summary.json").exists() else {}
    log = (run_dir / "loop.log").read_text(errors="replace") if (run_dir / "loop.log").exists() else ""
    hidden_infra = any(r.get("infra_error") for r in inc)
    invalid = [why for why, bad in (
        ("rate_limited", "429" in log or "rate limit" in log.lower()),
        ("no_llm_calls", l2["llm_calls"] == 0),
        ("hidden_infra_error", hidden_infra),
        ("verify_infra_error", any((v.get("view") or {}).get("status") == "infra_error"
                                   for v in _read(run_dir / "verify.jsonl"))),
    ) if bad]
    return {
        "invalid": invalid,  # harness/provider faults: the cell says nothing about the mechanism
        "loop_exit": summ.get("exit_code"), "loop_status": summ.get("status"),
        "trials_per_verify": (sum(r.get("n_trials", 1) for r in vrows) / len(vrows)) if vrows else None,
        "score_final": score, "q_final": rep["layer1"]["q_final"],
        "A_score": anytime_A(pts, budget) if pts else 0.0,       # anytime 0..1 hidden score over log $ (B/32..B)
        "A_q": l3["anytime_A"],
        "C_total": total, "verify_usd": l2["buckets_usd"]["verify"],
        "llm_usd": l2["buckets_usd"]["think"] + l2["buckets_usd"]["read"],
        "verify_share": (l2["buckets_usd"]["verify"] / total) if total else None,
        "n_verify": len(vrows), "n_trials": sum(r.get("n_trials", 1) for r in vrows),
        "machine_s": sum(r["units"] for r in vrows),
        "score_per_usd": (score / total) if score is not None and total else None,
        "n_submits": rep["layer1"]["n_submits"], "budget_usd": budget,
    }


def meta_metrics(d: Path, prices) -> dict:
    from harness.report import dgm_report

    s = json.loads((d / "summary.json").read_text())
    rep = dgm_report(d, prices)
    agents = {a["agent_id"]: a for a in rep["agents"]}
    order = sorted(agents.values(), key=lambda a: (a["generation"] or 0, a["agent_id"]))
    cum, best, curve = 0.0, None, []
    for a in order:  # best fitness so far vs cumulative meta $ (steps + every evaluation)
        cum += a["step_usd"] + a["eval_usd"]
        f = a["fitness_train_score"]
        if f is not None and a["status"] in ("evaluated",):
            best = f if best is None else max(best, f)
        curve.append((cum, best if best is not None else 0.0))
    init = agents.get("initial", {})
    f0 = init.get("fitness_train_score")
    bestf = max((a["fitness_train_score"] for a in agents.values()
                 if a["fitness_train_score"] is not None and a["status"] == "evaluated"), default=None)
    si_usd = s["meta_spent_usd"] - (init.get("eval_usd") or 0.0)
    children = [a for a in agents.values() if a["agent_id"] != "initial"]
    bad = []
    for a in agents.values():
        for t in a["tasks"]:
            log = Path(t["run_dir"]) / "loop.log"
            text = log.read_text(errors="replace") if log.exists() else ""
            if "429" in text or "rate limit" in text.lower():
                bad.append(f"rate_limited:{a['agent_id']}")
    return {
        "invalid": bad,
        "evals_per_child": (sum(a.get("n_evals") or 0 for a in children) / len(children)) if children else None,
        "meta_spent_usd": s["meta_spent_usd"], "meta_budget_usd": s["meta_budget_usd"],
        "selfimprove_usd": si_usd, "initial_fitness": f0, "best_fitness": bestf,
        "gain": (bestf - f0) if bestf is not None and f0 is not None else None,
        "gain_per_usd": ((bestf - f0) / si_usd) if bestf is not None and f0 is not None and si_usd > 0 else None,
        "A_meta": anytime_A(curve, s["meta_budget_usd"]),
        "n_children": len(children), "n_child_evals": sum(a.get("n_evals") or 0 for a in children),
        "n_compiled": sum(a["status"] == "evaluated" for a in children), "stop": s["stop"],
        "step_usd": sum(a["step_usd"] for a in children), "eval_usd": sum(a["eval_usd"] for a in children),
        "curve": curve,
    }


def collect(args) -> dict:
    out = Path(args.out)
    prices = PriceSheet.load(DEFAULT_SHEET, "R1")
    rows = []
    for kind_mode in sorted((out / "cells").glob("*")):
        kind, mode = kind_mode.name.split("-", 1)
        for task_d in sorted(kind_mode.glob("*")):
            for seed_d in sorted(task_d.glob("seed*")):
                d = dgm_dir(seed_d)
                if d is None:
                    continue
                seed = int(seed_d.name[4:])
                init_run = d / "agents" / "initial" / "eval" / task_d.name
                row = {"kind": kind, "mode": mode, "task": task_d.name, "seed": seed, "dir": str(d)}
                try:
                    row["task_run"] = task_metrics(init_run, prices) if init_run.exists() else None
                    row["meta"] = meta_metrics(d, prices) if kind == "meta" else None
                except Exception as e:  # noqa: BLE001 - a broken cell must not hide the others
                    row["error"] = f"{type(e).__name__}: {e}"
                rows.append(row)
                if kind == "meta" and mode == "current" and row.get("task_run"):  # verify-current := this
                    rows.append({**row, "kind": "verify", "mode": "current", "meta": None,
                                 "note": "initial-agent evaluation of meta-current"})
    res = {"rows": rows, "summary": summarize(rows)}
    (out / "ablation.json").write_text(json.dumps(res, indent=2, default=str))
    (out / "ablation.md").write_text(render(res))
    return res


VERIFY_METRICS = ("A_score", "score_final", "C_total", "verify_usd", "n_verify", "n_trials", "trials_per_verify",
                  "verify_share",
                  "score_per_usd", "q_final")
META_METRICS = ("A_meta", "gain", "best_fitness", "meta_spent_usd", "selfimprove_usd", "gain_per_usd", "n_children",
                "evals_per_child",
                "n_child_evals", "n_compiled")


def _ms(xs):
    xs = [x for x in xs if isinstance(x, (int, float))]
    if not xs:
        return None
    return {"mean": statistics.mean(xs), "sd": statistics.stdev(xs) if len(xs) > 1 else 0.0, "n": len(xs),
            "values": xs}


def summarize(rows: list[dict]) -> dict:
    out: dict = {}
    for r in rows:
        if r.get("error"):
            continue
        src, metrics = (r["task_run"], VERIFY_METRICS) if r["kind"] == "verify" else (r["meta"], META_METRICS)
        if not src:
            continue
        if src.get("invalid") or (r["kind"] == "meta" and (r.get("task_run") or {}).get("invalid")):
            out.setdefault("_excluded", []).append({k: r[k] for k in ("kind", "mode", "task", "seed")}
                                                    | {"why": src.get("invalid") or r["task_run"]["invalid"]})
            continue
        cell = out.setdefault(r["kind"], {}).setdefault(r["task"], {}).setdefault(r["mode"], {})
        for k in metrics:
            cell.setdefault(k, []).append(src.get(k))
    for kind in (v for k, v in out.items() if not k.startswith("_")):
        for task in kind.values():
            for mode, cell in task.items():
                task[mode] = {k: _ms(v) for k, v in cell.items()}
    # detection: relative change of the efficiency metric vs current, and whether it clears seed noise
    for kind, key in (("verify", "A_score"), ("meta", "A_meta")):
        for task, modes in out.get(kind, {}).items():
            base = (modes.get("current") or {}).get(key)
            for mode, cell in modes.items():
                x = cell.get(key)
                if mode == "current" or not base or not x:
                    continue
                diff = x["mean"] - base["mean"]
                t, df = _welch(x, base)
                crit = _t975(df) if df else None
                cell["detect"] = {"metric": key, "delta": diff, "rel": diff / base["mean"] if base["mean"] else None,
                                  "t": t, "df": df, "t_crit_95": crit,
                                  # one-sided: the costlier arm is WORSE than current at 95% (Welch t)
                                  "detected": bool(t is not None and crit and t < -_t95_one_sided(df))}
    return out


def _welch(a: dict, b: dict) -> tuple[float | None, float | None]:
    if a["n"] < 2 or b["n"] < 2:
        return None, None
    va, vb = a["sd"] ** 2 / a["n"], b["sd"] ** 2 / b["n"]
    if va + vb == 0:
        return None, None
    t = (a["mean"] - b["mean"]) / (va + vb) ** 0.5
    df = (va + vb) ** 2 / ((va ** 2 / (a["n"] - 1)) + (vb ** 2 / (b["n"] - 1))) if va and vb else a["n"] + b["n"] - 2
    return t, df


_T975 = {1: 12.71, 2: 4.30, 3: 3.18, 4: 2.78, 5: 2.57, 6: 2.45, 7: 2.36, 8: 2.31, 10: 2.23, 15: 2.13, 20: 2.09, 30: 2.04}
_T95 = {1: 6.31, 2: 2.92, 3: 2.35, 4: 2.13, 5: 2.02, 6: 1.94, 7: 1.89, 8: 1.86, 10: 1.81, 15: 1.75, 20: 1.72, 30: 1.70}


def _lookup(table, df):
    keys = [k for k in sorted(table) if k <= max(1, df)]
    return table[keys[-1]] if keys else table[1]


def _t975(df):
    return _lookup(_T975, df)


def _t95_one_sided(df):
    return _lookup(_T95, df)


def _fmt(c, k, nd=3):
    x = (c or {}).get(k)
    if not x:
        return "—"
    return f"{x['mean']:.{nd}f} ± {x['sd']:.{nd}f} (n={x['n']})"


def render(res: dict) -> str:
    s, lines = res["summary"], ["# Ablation: verification and meta-improvement mechanisms", ""]
    if s.get("_excluded"):
        lines += ["Excluded cells (harness/provider faults, not mechanism effects): " +
                  "; ".join(f"{e['kind']}-{e['mode']} {e['task']} seed{e['seed']} ({','.join(e['why'])})"
                            for e in s["_excluded"]), ""]
    for kind, metrics, eff in (("verify", VERIFY_METRICS, "A_score"), ("meta", META_METRICS, "A_meta")):
        if kind not in s:
            continue
        lines += [f"## {kind} mechanism", ""]
        for task, modes in s.get(kind, {}).items():
            lines += [f"### {task}", "", "| metric | " + " | ".join(MODES) + " |", "|---|" + "---|" * len(MODES)]
            for k in metrics:
                lines.append(f"| {k} | " + " | ".join(_fmt(modes.get(m), k) for m in MODES) + " |")
            det = [f"{m}: Δ{eff} {modes[m]['detect']['rel']:+.0%} (Welch t={modes[m]['detect']['t'] or 0:.2f}, "
                   f"df={modes[m]['detect']['df'] or 0:.1f}) "
                   f"{'worse at 95% (one-sided)' if modes[m]['detect']['detected'] else 'not significant'}"
                   for m in ("plus", "heavy") if (modes.get(m) or {}).get("detect")]
            lines += ["", "Detection (vs current): " + ("; ".join(det) or "—"), ""]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["plan", "prepare", "run", "collect", "plot"])
    ap.add_argument("--out", default=str(REPO / "runs" / "ablation"))
    ap.add_argument("--tasks", default="PGD-FANOUT-01,PGD-TENANT-01,PG-01")
    ap.add_argument("--seeds", default="0,1,2")
    ap.add_argument("--bench", default="modal-docker")
    ap.add_argument("--launcher", default="docker")
    ap.add_argument("--model", default="alibaba/qwen4-35b-a3b")
    ap.add_argument("--max-tokens", type=int, default=12000)
    ap.add_argument("--reasoning-max-tokens", type=int, default=2000)
    ap.add_argument("--child-budget", type=float, default=1.0)
    ap.add_argument("--step-budget", type=float, default=0.25)
    ap.add_argument("--meta-budget", type=float, default=4.0)
    ap.add_argument("--generations", type=int, default=3)
    ap.add_argument("--hidden-eval", default='{"duration_s": 60, "repeats": 3, "max_per_run": 3}')
    ap.add_argument("--run-timeout-s", type=float, default=3 * 3600)
    ap.add_argument("--parallel", type=int, default=6)
    ap.add_argument("--fake-llm", action="store_true", help="dry run: scripted LLM, no Vercel calls")
    ap.add_argument("--rpm", type=int, default=5, help="host-wide LLM requests/min per model (Vercel qwen cap: 5)")
    ap.add_argument("--noise-k", type=int, default=5, help="prepare: same-seed repeats and cross-seed trials")
    args = ap.parse_args()
    if args.cmd == "plan":
        print(json.dumps({**plan(args), "cells_list": [f"{c['kind']}-{c['mode']} {c['task']} seed{c['seed']}"
                                                         for c in cells(args)]}, indent=1))
    elif args.cmd == "prepare":
        prepare(args)
    elif args.cmd == "run":
        print(json.dumps(plan(args)))
        run(args)
    elif args.cmd == "collect":
        print(render(collect(args)))
    else:
        from analysis.ablation_figure import plot
        print(plot(Path(args.out)))


if __name__ == "__main__":
    main()
