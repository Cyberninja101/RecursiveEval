"""Read a finished run directory and compute the README measurements.

- Layer 1, service quality ("intelligence"): q of the final incumbent, from its hidden E and the task's calibration
  (card `reference`, else <runs>/_calibration/<task>.json); also the 0..1 hidden score.
- Layer 2, compute allocation: C by bucket (think | read | verify | meta), shares, think-to-measure ratio.
- Layer 3, allocation -> quality efficiency: anytime A, cost-to-target C(tau), verify $ per improvement,
  false-accept rate, fidelity mix, re-measure share, payback hours.
- DGM runs: the above per agent and generation, meta spend per generation, and RSI proxies (acceleration, meta-payback)
  on TRAIN tasks (held-out tasks do not exist yet, so these are not the README's held-out RSI metrics).
"""
from __future__ import annotations

import json
from pathlib import Path

from envs.postgres import family
from harness.calibrate import find_calibration
from harness.summary import TAUS, _read, layer3, spend, verify_diagnostics


def q_from_E(E: dict, ref: dict | None) -> tuple[dict, float | None]:
    if not ref or not E:
        return {}, None
    q_s = {}
    for s, e in E.items():
        ed, er = (ref.get("E_default") or {}).get(s), (ref.get("E_ref") or {}).get(s)
        q_s[s] = None if ed is None or er is None or er == ed else min(1.0, max(0.0, (e - ed) / (er - ed)))
    vals = list(q_s.values())
    return q_s, (None if any(v is None for v in vals) else sum(vals) / len(vals))


def reference_for(task: dict, start: Path) -> tuple[dict | None, str]:
    ref = task.get("reference") or {}
    if all(v is not None for v in (ref.get("E_default") or {}).values()) and ref.get("E_default"):
        return ref, "task card"
    cal = find_calibration(start, task["id"])
    return (cal, "calibration file (" + json.dumps(cal["protocol"]) + ")") if cal else (None, "none")


L1_STATS = ("good_tps", "slo_compliance", "p50_ms", "p95_ms", "p99_ms", "error_rate", "n_offered", "n_good",
            "n_late", "n_failed", "slo_met")


def layer1_scenarios(final: dict | None) -> dict:
    """README 1.3 reported metrics of the final incumbent's hidden run (median repeat): latency, throughput,
    reliability, plus database resources and server counters."""
    out = {}
    for sid, sc in ((final or {}).get("scenarios") or {}).items():
        st = sc.get("stats") or {}
        out[sid] = {"E": sc.get("E"), "q_s": (final.get("q_s") or {}).get(sid), "score": sc.get("score"),
                    **{k: st.get(k) for k in L1_STATS},
                    "feed_p99_ms": ((st.get("by_script") or {}).get("feed") or {}).get("p99_ms"),
                    "post_p99_ms": ((st.get("by_script") or {}).get("post") or {}).get("p99_ms"),
                    "fresh_probes": f"{st['probe']['fresh']}/{st['probe']['n']}" if st.get("probe") else None,
                    "invariant_ok": sc.get("invariant_ok"), "resources": sc.get("resources"),
                    "cache_hit_pct": ((sc.get("diagnostics") or {}).get("database") or {}).get("cache_hit_pct"),
                    "task_specific": fanout_specific(st, sc.get("design"))}
    return out


def fanout_specific(st: dict, design: dict | None) -> dict | None:
    """PGD-FANOUT-01 quality beyond latency/throughput/reliability: feed correctness, freshness, the cost of
    the design (precompute time, storage), background work, and the read/write split."""
    pr, se, tk = st.get("probe"), st.get("settled"), st.get("tick")
    if not (pr or se):
        return None
    bad = lambda g: (g or {}).get("wrong", 0) + (g or {}).get("dup", 0) + (g or {}).get("misordered", 0)  # noqa
    by = st.get("by_script") or {}
    return {
        "fresh_fraction": (pr["fresh"] / pr["n"]) if pr and pr["n"] else None,       # gate >= 0.98 within freshness_s
        "fresh_missing_posts": (pr or {}).get("missing"),
        "settled_exact_fraction": (se["fresh"] / se["n"]) if se and se["n"] else None,  # gate == 1 after settle
        "settled_missing_posts": (se or {}).get("missing"),
        "invalid_items": bad(pr) + bad(se),                                            # gate == 0
        "unanswered_reads": (pr or {}).get("unanswered", 0) + (se or {}).get("unanswered", 0),
        "feed_p99_ms": (by.get("feed") or {}).get("p99_ms"), "post_p99_ms": (by.get("post") or {}).get("p99_ms"),
        "feed_good": (by.get("feed") or {}).get("n_good"), "post_good": (by.get("post") or {}).get("n_good"),
        "tick_p50_ms": (tk or {}).get("p50_ms"), "tick_max_ms": (tk or {}).get("max_ms"),
        **({k: design.get(k) for k in ("bundle_load_s", "sut_mb_after_load", "sut_mb_after_run")} if design else {}),
        # write amplification (bytes): SUT growth during the run per completed post (fan-out-on-write copies a post
        # into followers' inboxes; fan-out-on-read stores it once)
        "write_amp_kb_per_post": _write_amp(design, by.get("post")),
        # staleness-lag distribution: share of probes fully fresh at window w; pXX = smallest w reaching XX%
        "staleness_cdf": (pr or {}).get("staleness_cdf"),
        **{f"staleness_p{q}_s": _cdf_quantile((pr or {}).get("staleness_cdf"), q / 100) for q in (50, 90, 99)},
    }


def _write_amp(design: dict | None, post: dict | None) -> float | None:
    if not design or not post or not post.get("n_completed") or design.get("sut_mb_after_run") is None:
        return None
    return round((design["sut_mb_after_run"] - design["sut_mb_after_load"]) * 1e3 / post["n_completed"], 3)


def _cdf_quantile(cdf: dict | None, q: float):
    """Smallest measured window whose fresh share >= q ('<= w s'); '> max' when no window reaches q."""
    if not cdf:
        return None
    pts = sorted((float(w), v) for w, v in cdf.items() if v is not None)
    for w, v in pts:
        if v >= q:
            return w
    return f">{pts[-1][0]:g}" if pts else None


def task_run_report(run_dir: Path, prices=None) -> dict:
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / "run.json").read_text())
    task = family.load_task(meta["task_id"])
    ref, ref_src = reference_for(task, run_dir)
    ledger, verify = _read(run_dir / "ledger.jsonl"), _read(run_dir / "verify.jsonl")
    inc = _read(run_dir / "incumbents.jsonl")
    for r in inc:  # post-hoc q from calibration (gate failure -> 0)
        if r.get("hidden") == "done" and r.get("q") is None:
            r["q_s"], q = q_from_E(r.get("E") or {}, ref)
            r["q"] = 0.0 if r.get("gate_failures") else q
    sp, vd = spend(ledger), verify_diagnostics(verify)
    budget = meta["budget_usd"]
    l3 = layer3(inc, budget, task.get("noise_band_q", 0.05), vd["verify_usd"])
    done = [r for r in inc if r.get("hidden") == "done"]
    final = max(done, key=lambda r: (r["cost_at_submit"], r["t_wall"])) if done else None
    payback = None
    if final and ref and final.get("E"):
        s1 = task["scenarios"][0]
        e_def, e_loop = (ref.get("E_default") or {}).get(s1), final["E"].get(s1)
        if e_def and e_loop:
            r_prod = task["slo"][s1].get("rate_tps", 0) * (prices.prod_scale if prices else 16) * 3600
            saving = r_prod * (1 / e_def - 1 / e_loop)
            payback = sp["total_usd"] / saving if saving > 0 else float("inf")
    return {
        "run_dir": str(run_dir), "task_id": task["id"], "budget_usd": budget, "reference": ref_src,
        "layer1": {"q_final": final.get("q") if final else None, "score_final": final.get("score") if final else None,
                   "scenarios": layer1_scenarios(final),
                   "E_final": final.get("E") if final else None, "gate_failures": final.get("gate_failures") if final else None,
                   "tier": final.get("tier") if final else None, "bundle_sha": final.get("bundle_sha") if final else None,
                   "n_submits": len(inc), "n_hidden_done": len(done)},
        "layer2": {"C_total": sp["total_usd"], "buckets_usd": sp["buckets_usd"], "shares": sp["shares"],
                   "think_to_measure": sp["think_to_measure_ratio"], "llm_calls": sp["llm_calls"], "tokens": sp["tokens"],
                   "llm_usd_by_purpose": sp["llm_usd_by_purpose"],
                   "provider_billed_llm_usd": sp["provider_billed_llm_usd"],
                   "n_calls_with_provider_cost": sp["n_calls_with_provider_cost"]},
        "layer3": {"anytime_A": l3["anytime_A"], "cost_to_target": l3["cost_to_target"],
                   "verify_usd_per_improvement": l3["verify_usd_per_improvement"],
                   "false_accept_rate": l3["false_accept_rate"], "q_curve": l3["q_curve"],
                   "n_verify": vd["n_verify"], "fidelity_mix_usd_share": vd["fidelity_mix_usd_share"],
                   "remeasure_share": vd["remeasure_share"], "n_distinct_candidates": vd["n_distinct_configs"],
                   "payback_hours": payback,
                   "q_per_usd": (final["q"] / sp["total_usd"]) if final and final.get("q") is not None and sp["total_usd"] else None},
    }


def dgm_report(dgm_dir: Path, prices=None) -> dict:
    dgm_dir = Path(dgm_dir)
    summ = json.loads((dgm_dir / "summary.json").read_text())
    agents = {}
    for m in sorted((dgm_dir / "agents").glob("*/metadata.json")):
        a = json.loads(m.read_text())
        step_rows = _read(m.parent / "step" / "ledger.jsonl") if (m.parent / "step").exists() else []
        for p in (m.parent / "step").rglob("ledger.jsonl") if (m.parent / "step").exists() else []:
            if p != m.parent / "step" / "ledger.jsonl":
                step_rows += _read(p)
        runs = [task_run_report(t["run_dir"], prices) for t in a.get("per_task", []) if t.get("run_dir")]
        # every evaluation of this agent (meta_mode plus/heavy add eval_r<k>/ runs): all charged to the meta budget
        eval_rows = [row for p in sorted(m.parent.glob("eval*/*/ledger.jsonl")) for row in _read(p)]
        eval_usd = spend(eval_rows)["total_usd"] if eval_rows else sum(r["layer2"]["C_total"] for r in runs)
        agents[a["agent_id"]] = {
            "agent_id": a["agent_id"], "parent_id": a.get("parent_id"), "generation": a.get("generation"),
            "entry": a.get("entry"), "status": a.get("status"), "fitness_train_score": a.get("fitness"),
            "n_evals": a.get("n_evals", 1 if a.get("per_task") else 0), "fitness_evals": a.get("fitness_evals"),
            "step_usd": spend(step_rows)["total_usd"] if step_rows else 0.0, "eval_usd": eval_usd,
            "tasks": runs}
    gens = {}
    for a in agents.values():
        g = gens.setdefault(a["generation"], {"generation": a["generation"], "agents": [], "meta_usd": 0.0})
        g["agents"].append(a["agent_id"])
        g["meta_usd"] += a["step_usd"] + a["eval_usd"]
    rsi = []
    for a in agents.values():  # train-task proxies of README 3.5, child vs parent
        p = agents.get(a["parent_id"]) if a["parent_id"] else None
        if not p or not a["tasks"]:
            continue
        for tr in a["tasks"]:
            pr = next((x for x in p["tasks"] if x["task_id"] == tr["task_id"]), None)
            if not pr:
                continue
            row = {"child": a["agent_id"], "parent": p["agent_id"], "task_id": tr["task_id"], "M_child_step_usd": a["step_usd"],
                   "q_parent": pr["layer1"]["q_final"], "q_child": tr["layer1"]["q_final"],
                   "A_parent": pr["layer3"]["anytime_A"], "A_child": tr["layer3"]["anytime_A"]}
            for tau in TAUS:
                cp = (pr["layer3"]["cost_to_target"] or {}).get(str(tau))
                cc = (tr["layer3"]["cost_to_target"] or {}).get(str(tau))
                row[f"alpha@{tau}"] = (cp / cc) if cp and cc else None
                # README censoring: parent never reached tau (C = inf) but the child did -> alpha >= B_parent / C_child
                row[f"alpha_lower_bound@{tau}"] = (pr["budget_usd"] / cc) if cc and not cp else None
                row[f"meta_payback_tasks@{tau}"] = (a["step_usd"] / (cp - cc)) if cp and cc and cp > cc else None
            rsi.append(row)
    return {"dgm_dir": str(dgm_dir), "stop": summ["stop"], "archive": summ["archive"], "best": summ["best"],
            "meta_budget_usd": summ["meta_budget_usd"], "meta_spent_usd": summ["meta_spent_usd"],
            "generations": sorted(gens.values(), key=lambda g: g["generation"]), "agents": list(agents.values()),
            "rsi_train_proxy": rsi,
            "note": "RSI rows compare child vs parent on TRAIN tasks; README RSI metrics need held-out tasks (none yet)."}


def _f(x, nd=3):
    return "—" if x is None else (f"{x:.{nd}f}" if isinstance(x, float) else str(x))


def _alpha(r: dict, tau: float) -> str:
    if r.get(f"alpha@{tau}") is not None:
        return f"{r[f'alpha@{tau}']:.2f}"
    lb = r.get(f"alpha_lower_bound@{tau}")
    return f"≥{lb:.2f} (parent never reached)" if lb is not None else "—"


def render(rep: dict) -> str:
    rows = [(a, t) for a in rep["agents"] for t in a["tasks"]] if "agents" in rep else [(None, rep)]
    out = []
    if "agents" in rep:
        out.append(f"DGM {rep['dgm_dir']}\nstop: {rep['stop']} | archive {rep['archive']} | best {rep['best']} | "
                   f"meta ${rep['meta_spent_usd']:.3f} of ${rep['meta_budget_usd']:.2f}")
        out.append("\n| gen | agents | meta $ (steps + evals) |\n|---|---|---|")
        out += [f"| {g['generation']} | {', '.join(g['agents'])} | {g['meta_usd']:.3f} |" for g in rep["generations"]]
    out.append("\n| agent | task | q final | score | C $ | think $ | read $ | verify $ | think:measure | A | C(0.8) | "
               "verify $/improvement | n verify | tier |\n|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for a, t in rows:
        b = t["layer2"]["buckets_usd"]
        ctt = (t["layer3"]["cost_to_target"] or {}).get("0.8")
        out.append(f"| {a['agent_id'] if a else '-'} | {t['task_id']} | {_f(t['layer1']['q_final'])} | "
                   f"{_f(t['layer1']['score_final'])} | {t['layer2']['C_total']:.3f} | {b['think']:.3f} | {b['read']:.3f} | "
                   f"{b['verify']:.3f} | {_f(t['layer2']['think_to_measure'], 2)} | {_f(t['layer3']['anytime_A'])} | "
                   f"{_f(ctt)} | {_f(t['layer3']['verify_usd_per_improvement'])} | {t['layer3']['n_verify']} | "
                   f"{t['layer1']['tier']} |")
    out.append("\nLayer 1 (final incumbent, hidden run)\n| agent | task | scenario | E | q_s | good tps | compliance | "
               "p50 | p95 | p99 | feed p99 | post p99 | errors | SLO | db CPU-s | db peak MiB |\n"
               "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for a, t in rows:
        for sid, m in (t["layer1"].get("scenarios") or {}).items():
            r = m.get("resources") or {}
            out.append(f"| {a['agent_id'] if a else '-'} | {t['task_id']} | {sid} | {_f(m['E'], 0)} | {_f(m['q_s'])} | "
                       f"{_f(m['good_tps'], 1)} | {_f(m['slo_compliance'])} | {_f(m['p50_ms'], 1)} | {_f(m['p95_ms'], 1)} | "
                       f"{_f(m['p99_ms'], 1)} | {_f(m['feed_p99_ms'], 1)} | {_f(m['post_p99_ms'], 1)} | "
                       f"{_f(m['error_rate'], 4)} | {'met' if m['slo_met'] else 'missed'} | {_f(r.get('cpu_s'), 1)} | "
                       f"{_f(r.get('peak_mem_mib'), 0)} |")
    spec_rows = [(a, t, sid, m["task_specific"]) for a, t in rows
                 for sid, m in (t["layer1"].get("scenarios") or {}).items() if m.get("task_specific")]
    if spec_rows:
        out.append("\nLayer 1, fan-out specific (final incumbent, hidden run)\n| agent | scenario | fresh probes | "
                   "settled exact | invalid items | unanswered | feed p99 | post p99 | tick p50/max ms | bundle load s | "
                   "storage MB load→run | write KB/post | staleness p50/p90/p99 s | db OOM |\n"
                   "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
        for a, t, sid, x in spec_rows:
            r = (t["layer1"]["scenarios"][sid].get("resources") or {})
            out.append(f"| {a['agent_id'] if a else '-'} | {sid} | {_f(x['fresh_fraction'])} | "
                       f"{_f(x['settled_exact_fraction'])} | {x['invalid_items']} | {x['unanswered_reads']} | "
                       f"{_f(x['feed_p99_ms'], 1)} | {_f(x['post_p99_ms'], 1)} | {_f(x['tick_p50_ms'], 1)}/"
                       f"{_f(x['tick_max_ms'], 1)} | {_f(x.get('bundle_load_s'), 1)} | {_f(x.get('sut_mb_after_load'), 1)}→"
                       f"{_f(x.get('sut_mb_after_run'), 1)} | {_f(x.get('write_amp_kb_per_post'), 2)} | "
                       f"{_f(x.get('staleness_p50_s'))}/{_f(x.get('staleness_p90_s'))}/{_f(x.get('staleness_p99_s'))} | "
                       f"{_f(r.get('oom_kills'))} |")
    if rep.get("rsi_train_proxy"):
        out.append("\nRSI (train-task proxy)\n| child | parent | q parent → child | A parent → child | α@0.8 | step $ |\n"
                   "|---|---|---|---|---|---|")
        out += [f"| {r['child']} | {r['parent']} | {_f(r['q_parent'])} → {_f(r['q_child'])} | {_f(r['A_parent'])} → "
                f"{_f(r['A_child'])} | {_alpha(r, 0.8)} | {r['M_child_step_usd']:.3f} |" for r in rep["rsi_train_proxy"]]
    ref = rows[0][1]["reference"] if rows else "none"
    out.append(f"\nq reference: {ref}")
    return "\n".join(out)


def report(path: Path, prices=None) -> dict:
    path = Path(path)
    rep = dgm_report(path, prices) if (path / "agents").exists() else task_run_report(path, prices)
    (path / "report.json").write_text(json.dumps(rep, indent=2, default=str))
    return rep
