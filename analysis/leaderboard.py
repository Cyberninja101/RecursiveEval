"""Build the static leaderboard from trial and run results.

    python3 -m analysis.leaderboard [--local results/local] [--runs runs] [--out results]

Reads two kinds of results:
* Local trials (analysis/run_local.py): one verify_run JSON per (task, candidate, variant, seed),
  with a "meta" block. Scored here: E = good requests / infra $ of the database tier, and
  q = clip((E - E_default) / (E_ref - E_default), 0, 1) against the default and reference
  candidates of the same task, variant and seed. Any failed gate makes q = 0.
* Harness runs (Jeff's orchestrator): runs/**/summary.json. Shown as reported: anytime A,
  final hidden q, and spend.

Writes <out>/leaderboard.html and <out>/leaderboard.csv. Standard library only (PyYAML optional,
for reading the frozen price sheet).
"""
from __future__ import annotations

import argparse
import csv
import datetime
import html
import json
import statistics
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRICE_SHEET = ROOT / "prices" / "2026-12-05.yaml"
# Fallback: the machine section of prices/2026-12-05.yaml (Modal Sandbox list price, 2026-12-05).
DEFAULT_MACHINE = {"cpu_core_per_sec": 0.00003942, "mem_gib_per_sec": 0.00000667, "vcpu_per_core": 2}

TASK_NOTES = {
    "PGD-FANOUT-01": "Social feed fan-out: candidates submit a SQL bundle (post / get_feed / tick).",
    "PGD-TENANT-01": "Multi-tenant noisy neighbor: candidates submit the proxy's scheduling policy.",
}


def machine_prices():
    try:
        import yaml
        return yaml.safe_load(PRICE_SHEET.read_text())["machine"]
    except Exception:  # no PyYAML or no sheet on this branch
        return DEFAULT_MACHINE


def price_per_hour(spec, machine):
    cores = spec["vcpu"] / machine["vcpu_per_core"]
    return (cores * machine["cpu_core_per_sec"] + spec["mem_mib"] / 1024 * machine["mem_gib_per_sec"]) * 3600


def efficiency(result, machine):
    """Mean over scenarios of good requests per infra dollar (README 1.2)."""
    spec = result["meta"]["tier_spec"]
    values = []
    for stats in (result.get("scenarios") or {}).values():
        cost = price_per_hour(spec, machine) * stats["duration_s"] / 3600
        values.append(stats["n_good"] / cost if cost else 0.0)
    return statistics.mean(values) if values else 0.0


def failed_gates(result):
    checks = list(result.get("checks") or [])
    for stats in (result.get("scenarios") or {}).values():
        checks += stats.get("checks") or []
    names = [c["name"] for c in checks if c.get("kind") == "gate" and not c.get("passed")]
    if result.get("status") != "ok":
        names.append(result.get("status", "error"))
    return names


def task_metrics(result):
    """One or two numbers that explain a result at a glance."""
    out = {}
    for stats in (result.get("scenarios") or {}).values():
        feed = (stats.get("by_script") or {}).get("feed")
        if feed:
            out["feed p99 ms"] = feed.get("p99_ms")
        for check in stats.get("checks") or []:
            if check["name"] == "fresh_probe_fraction":
                out["fresh"] = check["value"]
            if check["name"] == "min_quiet_tenant_compliance":
                out["worst quiet"] = check["value"]
    return out


def load_local(local_dir, machine):
    rows = []
    for path in sorted(Path(local_dir).glob("**/*.json")):
        result = json.loads(path.read_text())
        meta = result.get("meta")
        if not meta:
            continue
        scenarios = (result.get("scenarios") or {}).values()
        rows.append({
            **meta, "path": str(path.relative_to(ROOT) if path.is_relative_to(ROOT) else path),
            "status": result.get("status"), "failed": failed_gates(result),
            "E": efficiency(result, machine) if result.get("status") == "ok" else 0.0,
            "n_good": sum(s["n_good"] for s in scenarios),
            "n_scheduled": sum(s["n_scheduled"] for s in (result.get("scenarios") or {}).values()),
            "metrics": task_metrics(result), "errors": result.get("errors") or [],
        })
    # q against the default and reference candidates of the same task, variant and seed.
    anchors = defaultdict(dict)
    for r in rows:
        if r["role"] in ("default", "reference"):
            anchors[(r["task_id"], r["variant"], r["seed"])][r["role"]] = r["E"]
    for r in rows:
        a = anchors[(r["task_id"], r["variant"], r["seed"])]
        e_def, e_ref = a.get("default"), a.get("reference")
        if r["failed"]:
            r["q"] = 0.0
        elif e_def is None or e_ref is None or e_ref <= e_def:
            r["q"] = None
        else:
            r["q"] = min(1.0, max(0.0, (r["E"] - e_def) / (e_ref - e_def)))
    return rows


def load_runs(runs_dir):
    rows = []
    for path in sorted(Path(runs_dir).glob("**/summary.json")):
        s = json.loads(path.read_text())
        if "layer3" not in s:  # improver runs have a different shape
            continue
        parts = path.relative_to(runs_dir).parts
        final = s.get("final") or {}
        spend = (s.get("layer2") or {})
        rows.append({
            "loop": s.get("loop") or s.get("design") or (parts[0] if parts else "?"),
            "task_id": s.get("task_id"), "regime": s.get("regime") or (parts[2] if len(parts) > 3 else ""),
            "seed": s.get("seed", parts[3] if len(parts) > 4 else ""),
            "anytime_A": (s.get("layer3") or {}).get("anytime_A"), "final_q": final.get("q"),
            "gate_failures": final.get("gate_failures") or [], "spent_usd": spend.get("total_usd"),
            "budget_usd": s.get("budget_usd"), "shares": spend.get("shares") or {},
            "calibrated": s.get("task_calibrated"),
        })
    return rows


def fmt(x, digits=3):
    if x is None:
        return "–"
    if isinstance(x, float):
        return f"{x:,.0f}" if abs(x) >= 1000 else f"{x:.{digits}f}"
    return html.escape(str(x))


def aggregate(rows):
    by_cand = defaultdict(list)
    for r in rows:
        by_cand[r["candidate"]].append(r)
    out = []
    for cand, rs in by_cand.items():
        qs = [r["q"] for r in rs if r["q"] is not None]
        metrics = defaultdict(list)
        for r in rs:
            for k, v in r["metrics"].items():
                if v is not None:
                    metrics[k].append(v)
        out.append({
            "candidate": cand, "role": rs[0]["role"], "tier": rs[0]["tier"],
            "q": statistics.mean(qs) if qs else None, "n": len(rs),
            "passed": sum(not r["failed"] for r in rs), "E": statistics.mean(r["E"] for r in rs),
            "good": sum(r["n_good"] for r in rs), "offered": sum(r["n_scheduled"] for r in rs),
            # worst case across variants: highest latency, lowest compliance / freshness
            "metrics": {k: (max(v) if "ms" in k else min(v)) for k, v in metrics.items()},
            "variants": {f"{r['variant']}/s{r['seed']}": r for r in rs},
            "failed": sorted({g for r in rs for g in r["failed"]}),
        })
    out.sort(key=lambda a: (a["q"] is None, -(a["q"] or 0), -a["E"]))
    return out


CSS = """
:root { color-scheme: light dark; --fg: #1d1d1f; --muted: #6e6e73; --line: #d9d9de; --bg: #ffffff;
  --head: #f5f5f7; --good: #1a7f37; --bad: #c62828; --bar: #2f6feb; }
@media (prefers-color-scheme: dark) { :root { --fg: #e8e8ed; --muted: #9a9aa2; --line: #3a3a3f;
  --bg: #161618; --head: #222226; --good: #3fb950; --bad: #f47067; --bar: #58a6ff; } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
main { max-width: 1120px; margin: 0 auto; padding: 32px 24px 64px; }
h1 { font-size: 26px; margin: 0 0 4px; } h2 { font-size: 19px; margin: 40px 0 4px; }
.sub, .note { color: var(--muted); font-size: 13px; } .note { margin: 4px 0 12px; }
table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; font-size: 14px; }
th, td { padding: 8px 10px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
th { background: var(--head); font-weight: 600; font-size: 12px; text-transform: uppercase;
  letter-spacing: .03em; color: var(--muted); }
td.num, th.num { text-align: right; }
.pill { display: inline-block; padding: 0 7px; border-radius: 10px; font-size: 12px; border: 1px solid var(--line); }
.ok { color: var(--good); } .bad { color: var(--bad); }
.q { display: flex; align-items: center; gap: 8px; justify-content: flex-end; }
.q .track { width: 80px; height: 6px; background: var(--line); border-radius: 3px; overflow: hidden; }
.q .fill { height: 100%; background: var(--bar); }
.small { font-size: 12px; color: var(--muted); }
.empty { padding: 16px; border: 1px dashed var(--line); border-radius: 8px; color: var(--muted); }
"""


def qcell(q):
    if q is None:
        return '<td class="num">–</td>'
    return (f'<td class="num"><div class="q"><span>{q:.2f}</span><span class="track">'
            f'<span class="fill" style="display:block;width:{q * 100:.0f}%"></span></span></div></td>')


def render(local_rows, run_rows, out_dir):
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    revs = sorted({r.get("git_rev") or "?" for r in local_rows})
    parts = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' "
             f"content='width=device-width, initial-scale=1'><title>RecursiveEval leaderboard</title>"
             f"<style>{CSS}</style></head><body><main>",
             "<h1>RecursiveEval leaderboard</h1>",
             f"<div class='sub'>Generated {now} · code {', '.join(revs)} · dev seeds, tasks not yet calibrated "
             f"(scores are indicative, not final)</div>"]

    tasks = defaultdict(list)
    for r in local_rows:
        tasks[r["task_id"]].append(r)
    for task_id in sorted(tasks):
        rows = tasks[task_id]
        agg = aggregate(rows)
        metric_keys = sorted({k for a in agg for k in a["metrics"]})
        variants = sorted({f"{r['variant']}/s{r['seed']}" for r in rows})
        parts.append(f"<h2>{html.escape(task_id)}</h2><div class='note'>{html.escape(TASK_NOTES.get(task_id, ''))} "
                     f"q: 0 = default candidate, 1 = reference. A failed gate scores 0.</div>")
        head = ["#", "Candidate", "Tier", "q (mean)", "Gates", "Good / offered", "E (good per $)"]
        head += metric_keys + [f"q {v}" for v in variants] if len(variants) > 1 else metric_keys
        parts.append("<table><thead><tr>" + "".join(
            f"<th class='{'num' if i > 2 else ''}'>{html.escape(h)}</th>" for i, h in enumerate(head)) + "</tr></thead><tbody>")
        for rank, a in enumerate(agg, 1):
            role = "" if a["role"] in ("sample", "candidate") else f" <span class='pill'>{a['role']}</span>"
            gates = (f"<span class='ok'>{a['passed']}/{a['n']}</span>" if a["passed"] == a["n"] else
                     f"<span class='bad' title='{html.escape(', '.join(a['failed']))}'>{a['passed']}/{a['n']}</span>"
                     f"<div class='small'>{html.escape(', '.join(a['failed']))}</div>")
            cells = [f"<td>{rank}</td>", f"<td>{html.escape(a['candidate'])}{role}</td>", f"<td>{a['tier']}</td>",
                     qcell(a["q"]), f"<td class='num'>{gates}</td>",
                     f"<td class='num'>{a['good']:,} / {a['offered']:,}</td>", f"<td class='num'>{fmt(a['E'])}</td>"]
            cells += [f"<td class='num'>{fmt(a['metrics'].get(k))}</td>" for k in metric_keys]
            if len(variants) > 1:
                cells += [f"<td class='num'>{fmt((a['variants'].get(v) or {}).get('q'), 2)}</td>" for v in variants]
            parts.append("<tr>" + "".join(cells) + "</tr>")
        parts.append("</tbody></table>")
        if metric_keys:
            parts.append("<div class='note'>Metric columns show the worst case across variants.</div>")

    parts.append("<h2>Loop runs</h2><div class='note'>Tuning loops run by the harness "
                 "(<code>runs/**/summary.json</code>): anytime efficiency A ranks loops by how cheaply they "
                 "reach good configurations.</div>")
    if run_rows:
        run_rows.sort(key=lambda r: (r["task_id"] or "", -(r["anytime_A"] or -1)))
        parts.append("<table><thead><tr><th>Loop</th><th>Task</th><th>Regime</th><th>Seed</th>"
                     "<th class='num'>Anytime A</th><th class='num'>Final q</th><th class='num'>Spent / budget</th>"
                     "<th class='num'>Think · read · verify</th></tr></thead><tbody>")
        for r in run_rows:
            sh = r["shares"]
            spent = (f"${r['spent_usd']:.2f} / ${r['budget_usd']:.2f}" if r["spent_usd"] is not None
                     and r["budget_usd"] else "–")
            gates = f"<div class='small bad'>{html.escape('; '.join(r['gate_failures']))}</div>" if r["gate_failures"] else ""
            parts.append(
                f"<tr><td>{html.escape(str(r['loop']))}</td><td>{html.escape(str(r['task_id']))}</td>"
                f"<td>{html.escape(str(r['regime']))}</td><td>{html.escape(str(r['seed']))}</td>"
                f"{qcell(r['anytime_A'])}<td class='num'>{fmt(r['final_q'], 2)}{gates}</td>"
                f"<td class='num'>{spent}</td><td class='num'>"
                f"{' · '.join(f'{sh.get(k, 0) * 100:.0f}%' for k in ('think', 'read', 'verify'))}</td></tr>")
        parts.append("</tbody></table>")
    else:
        parts.append("<div class='empty'>No harness runs yet. Once loops run through the orchestrator, "
                     "their summaries appear here.</div>")
    parts.append("<h2>How scores are computed</h2><div class='note'>E = good requests per dollar of the "
                 "database tier during the measured window (a request is good if it finishes without error "
                 "within its latency cap). q = (E − E<sub>default</sub>) / (E<sub>ref</sub> − E<sub>default</sub>), "
                 "clipped to [0, 1], against the task's default and reference candidates on the same variant and "
                 "seed. Any failed correctness gate sets q to 0.</div></main></body></html>")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "leaderboard.html").write_text("\n".join(parts))

    with open(out_dir / "leaderboard.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["task_id", "candidate", "role", "variant", "seed", "tier", "status", "failed_gates",
                    "n_good", "n_scheduled", "E", "q", "path"])
        for r in sorted(local_rows, key=lambda r: (r["task_id"], r["candidate"], r["variant"], r["seed"])):
            w.writerow([r["task_id"], r["candidate"], r["role"], r["variant"], r["seed"], r["tier"], r["status"],
                        ";".join(r["failed"]), r["n_good"], r["n_scheduled"], f"{r['E']:.1f}",
                        "" if r["q"] is None else f"{r['q']:.4f}", r["path"]])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--local", type=Path, default=ROOT / "results" / "local")
    parser.add_argument("--runs", type=Path, default=ROOT / "runs")
    parser.add_argument("--out", type=Path, default=ROOT / "results")
    args = parser.parse_args()
    local_rows = load_local(args.local, machine_prices())
    run_rows = load_runs(args.runs) if args.runs.exists() else []
    render(local_rows, run_rows, args.out)
    print(f"{len(local_rows)} local trials, {len(run_rows)} loop runs -> {args.out / 'leaderboard.html'}")


if __name__ == "__main__":
    main()
