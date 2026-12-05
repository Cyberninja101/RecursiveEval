"""Render results.md from DGM run directories, one section per task, one row per agent (gen 0 = seed).

Safe to run while a DGM run is in progress: reads per-agent metadata.json (written as each agent finishes) and
per-eval summary.json / incumbents.jsonl, so every finished generation shows up.

  python -m analysis.dgm_results --out results.md \
      PGD-FANOUT-01=runs/fanout_qwen PGD-TENANT-01=runs/tenant_qwen PG-01=runs/pg01_qwen
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path


def _read_json(p: Path):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return None


def _jsonl(p: Path) -> list[dict]:
    try:
        return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    except (OSError, ValueError):
        return []


def find_dgm_dir(root: Path) -> Path | None:
    """The improver dir (holds dgm_metadata/agents) under a --runs root; newest if several."""
    cands = [p.parent for p in root.rglob("run.json") if (p.parent / "agents").is_dir()]
    return max(cands, key=lambda p: p.stat().st_mtime) if cands else None


def calibration(root: Path, task_id: str) -> dict | None:
    return _read_json(root / "_calibration" / f"{task_id}.json")


def q_of(E: float | None, cal: dict | None, sid: str = "S1") -> float | None:
    if E is None or not cal:
        return None
    ed, er = (cal.get("E_default") or {}).get(sid), (cal.get("E_ref") or {}).get(sid)
    if ed is None or er is None or er == ed:
        return None
    return min(1.0, max(0.0, (E - ed) / (er - ed)))


def _f(x, nd=3):
    return "–" if x is None else (f"{x:.{nd}f}" if isinstance(x, float) else str(x))


def crash_reason(run_dir: Path) -> str | None:
    log = run_dir / "loop.log"
    if not log.exists():
        return None
    lines = [x for x in log.read_text(errors="replace").splitlines() if x.strip()]
    status = next((x for x in reversed(lines) if '"loop_status"' in x), "")
    if "crashed" in status:
        err = next((x for x in reversed(lines) if "Error" in x or "Exception" in x), "crashed")
        return "crashed: " + err.strip()[:120]
    if "budget_exhausted" in status:
        return "budget exhausted"
    return None


def gate_values(run_dir: Path) -> str:
    """Gate check values of the last hidden-evaluated submission (e.g. worst quiet-tenant compliance)."""
    rows = [r for r in _jsonl(run_dir / "incumbents.jsonl") if r.get("hidden") == "done"]
    if not rows:
        return ""
    out = []
    for sid, s in (rows[-1].get("scenarios") or {}).items():
        for c in ((s or {}).get("stats") or {}).get("checks") or []:
            if c.get("value") is not None:
                out.append(f"{c['name']}={c['value']}{'' if c.get('passed') else '✗'}")
    return ", ".join(out)


def task_eval(meta: dict, cal: dict | None, agents_dir: Path) -> list[dict]:
    rows = []
    for t in meta.get("per_task") or []:
        d = agents_dir / meta["agent_id"] / "eval" / t["task_id"]  # metadata run_dir may be cwd-relative
        if not d.exists():
            d = Path(t["run_dir"])
        s = _read_json(d / "summary.json") or {}
        fin = s.get("final") or {}
        E = (fin.get("E") or {}).get("S1")
        q = 0.0 if fin.get("gate_failures") else q_of(E, cal)
        l2 = s.get("layer2") or {}
        b = l2.get("buckets_usd") or {}
        rows.append({"task_id": t["task_id"], "score": t.get("score"), "q": q, "E": E,
                     "gates": "; ".join(fin.get("gate_failures") or [])[:140],
                     "gate_values": gate_values(d), "tier": fin.get("tier"),
                     "think": (b.get("think") or 0) + (b.get("read") or 0), "verify": b.get("verify"),
                     "llm_calls": l2.get("llm_calls"), "n_verify": len(_jsonl(d / "verify.jsonl")),
                     "n_submits": s.get("n_submits"),
                     "note": crash_reason(d) or ("never submitted (scored 0)" if s and not s.get("n_submits") else None)})
    return rows


def render_task(label: str, root: Path) -> list[str]:
    out = [f"## {label}", ""]
    d = find_dgm_dir(root)
    if d is None:
        return out + [f"_not started (no DGM run under `{root}`)_", ""]
    run = _read_json(d / "run.json") or {}
    cfg = (run.get("args") or {}).get("dgm") or {}
    cal = calibration(root, label)
    summ = _read_json(d / "summary.json")
    out.append(f"- run dir: `{d}`")
    out.append(f"- model `{cfg.get('model')}`, generations {cfg.get('generations')}, self-improve/gen "
               f"{cfg.get('selfimprove_size')}, meta budget ${cfg.get('meta_budget_usd')}, per-task child budget "
               f"${cfg.get('child_budget_usd')}, step budget ${cfg.get('step_budget_usd')}")
    if cal:
        out.append(f"- calibration (same hidden protocol): E_default {_f(cal['E_default'].get('S1'), 0)}, "
                   f"E_ref {_f(cal['E_ref'].get('S1'), 0)} (ref tier {cal.get('ref_tier', {}).get('S1')}); "
                   f"hidden protocol {cal.get('protocol')}")
    state = f"finished — {summ['stop']}, meta spent ${summ['meta_spent_usd']:.3f}" if summ else "running"
    out.append(f"- state: {state}")
    out.append("")
    agents = {}
    for p in sorted((d / "agents").glob("*/metadata.json")):
        m = _read_json(p)
        if m:
            agents[m["agent_id"]] = m
    gens = {}
    for m in agents.values():
        gens.setdefault(m.get("generation", 0), []).append(m)
    out += ["| gen | agent | parent | diagnosed on | status | hidden score (fitness) | q | final tier | "
            "gate values (last hidden eval) | think $ | verify $ | LLM calls | verifies | submits | notes |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    best = None
    best_by_gen = []
    for g in sorted(gens):
        for m in sorted(gens[g], key=lambda m: m["agent_id"]):
            ev = task_eval(m, cal, d / "agents")
            status = m.get("status") or ("evaluating" if m.get("step_status") or m["agent_id"] == "initial"
                                         else "self-improving")
            if m.get("problems"):
                status += f" ({'; '.join(m['problems'])[:80]})"
            if not ev:
                out.append(f"| {g} | {m['agent_id']} | {m.get('parent_id') or '–'} | {m.get('entry') or '–'} | {status} "
                           f"| {_f(m.get('fitness'))} | – | – | – | – | – | – | – | – | {m.get('error', '')[:100]} |")
            for e in ev:
                out.append(f"| {g} | {m['agent_id']} | {m.get('parent_id') or '–'} | {m.get('entry') or '–'} | "
                           f"{status} | {_f(e['score'])} | {_f(e['q'])} | {e['tier'] or '–'} | "
                           f"{e['gate_values'] or '–'} | {_f(e['think'], 4)} | {_f(e['verify'], 4)} | "
                           f"{e['llm_calls'] or 0} | {e['n_verify']} | {e['n_submits'] or 0} | "
                           f"{'; '.join(x for x in (e['note'], e['gates']) if x) or ''} |")
            if m.get("fitness") is not None and (best is None or m["fitness"] > best[1]):
                best = (m["agent_id"], m["fitness"])
        best_by_gen.append(f"gen {g}: {best[0]} ({best[1]:.3f})" if best else f"gen {g}: –")
    out += ["", "Best-so-far by generation: " + " → ".join(best_by_gen), ""]
    gl = _jsonl(d / "dgm_metadata.jsonl")
    if gl:
        out += ["| gen | parent ← entry | children | compiled | archive | meta $ spent (cum.) |", "|---|---|---|---|---|---|"]
        for r in gl:
            out.append(f"| {r['generation']} | {', '.join(f'{p} ← {e}' for p, e in r['selfimprove_entries'])} | "
                       f"{', '.join(r['children'])} | {', '.join(r['children_compiled']) or 'none'} | "
                       f"{', '.join(r['archive'])} | {r['meta_spent_usd']:.3f} |")
        out.append("")
    return out


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="results.md")
    ap.add_argument("--title", default="RecursiveEval — DGM (RSI) results, local Docker (CPU)")
    ap.add_argument("--preamble", default="")
    ap.add_argument("runs", nargs="+", help="TASK_ID=runs_root")
    a = ap.parse_args(argv)
    lines = [f"# {a.title}", "", f"_Updated {time.strftime('%Y-%m-%d %H:%M %Z')}. Regenerated per DGM generation by "
             "`python -m analysis.dgm_results`._", ""]
    if a.preamble:
        lines += [Path(a.preamble).read_text().rstrip(), ""]
    for spec in a.runs:
        label, root = spec.split("=", 1)
        lines += render_task(label, Path(root))
    Path(a.out).write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
