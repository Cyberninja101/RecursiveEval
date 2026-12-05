"""Seam between the harness and the Postgres environment integrator (teammate's orchestrator).

Contract source: zenny-ron:benchmarks/postgres-environment-integration-plan.md.
- harness -> integrator: one resolved trial spec per (candidate, tier, scenario, mode, seed).
- integrator -> harness: one trial result, shaped like the plan's sample (schema_version, status, passed_targets,
  score{value,version}, gates{}, metrics{}, resources{}, time_s{}, artifacts{}).
The plan's field names are illustrative and still moving: change them HERE only.

Provisional fields (not in the plan yet; agree with the integrator owner):
- spec.candidate.edits: opaque list of {"op": str, ...} edit requests (files/code in the DB container). Passed through.
- result.output: text output from the DB container (apply steps, postgres log tail). Capped before it reaches a loop.
- result.targets: per-target outcomes {name: {"value", "threshold", "passed"}}.
- status values other than "complete": candidate_error | infra_error | timeout.

IntegratorBench adapts an integrator to the existing bench contract (run(spec) -> legacy shape), so the env API,
budget holds, ledger and hidden evaluation keep working unchanged. loop_view_fields() is the one mapping from
trial results to what env.verify returns to a loop.
"""
from __future__ import annotations

import hashlib
import json
import math

from harness.ledger import new_id

TRIAL_SCHEMA_VERSION = 1
LOOP_VIEW_SCHEMA = "allocbench.verify_result/1"
STATUSES = {"complete", "candidate_error", "infra_error", "timeout"}
REQUIRED = {"schema_version": int, "trial_id": str, "status": str, "passed_targets": bool, "score": dict,
            "gates": dict, "metrics": dict, "time_s": dict}
OUTPUT_CAP_CHARS = 1500   # container output is pasted into prompts and billed to the loop as input tokens
MAX_EDITS_BYTES = 64 * 1024


# ---- requests -------------------------------------------------------------------------------------------------
def check_edits(edits) -> list[str]:
    """Structural check only (free, before anything runs). Semantics belong to the integrator."""
    if edits is None:
        return []
    if not isinstance(edits, list) or not all(isinstance(e, dict) and isinstance(e.get("op"), str) for e in edits):
        return ["edits: must be a list of objects, each with a string 'op'"]
    if len(json.dumps(edits)) > MAX_EDITS_BYTES:
        return [f"edits: larger than {MAX_EDITS_BYTES} bytes"]
    return []


def candidate_hash(config: dict, tier: str, edits) -> str:
    blob = json.dumps({"config": config, "tier": tier, "edits": edits or []}, sort_keys=True)
    return "sha256:" + hashlib.sha256(blob.encode()).hexdigest()[:16]


def trial_spec(spec: dict, scenario: dict, timeout_s: float) -> dict:
    """One trial per scenario (plan: Prepare(task revision, candidate, tier, mode, scenario, seed))."""
    config, edits = spec["config"], spec.get("edits")
    return {
        "schema_version": TRIAL_SCHEMA_VERSION,
        "trial_id": new_id("trial"),
        "task_id": spec["task_id"],
        "task_revision": spec.get("task_revision", 1),
        "mode": "hidden" if spec.get("check_invariants") else "dev",
        "candidate": {"kind": "postgres_config", "config": config, "edits": edits},
        "candidate_hash": candidate_hash(config, spec["tier"], edits),
        "tier": spec["tier"], "tier_spec": spec["tier_spec"], "loadgen_spec": spec["loadgen_spec"],
        "workload": spec["workload"], "scale": spec["scale"], "clients": spec["clients"], "jobs": spec["jobs"],
        "scenario": scenario, "warmup_s": spec["warmup_s"], "seed": spec["seed"], "timeout_s": timeout_s,
    }


# ---- results --------------------------------------------------------------------------------------------------
def _finite(x) -> bool:
    return not isinstance(x, float) or math.isfinite(x)


def validate_trial_result(r) -> list[str]:
    if not isinstance(r, dict):
        return ["result is not a JSON object"]
    bad = [f"missing or wrong type: {k}" for k, t in REQUIRED.items() if not isinstance(r.get(k), t)]
    if bad:
        return bad
    if r["schema_version"] != TRIAL_SCHEMA_VERSION:
        bad.append(f"schema_version {r['schema_version']} != {TRIAL_SCHEMA_VERSION}")
    if r["status"] not in STATUSES:
        bad.append(f"unknown status {r['status']!r}")
    v = r["score"].get("value")
    if v is not None and (not isinstance(v, (int, float)) or not _finite(v)):
        bad.append("score.value must be a finite number or null")
    if not all(isinstance(g, bool) for g in r["gates"].values()):
        bad.append("gates values must be booleans")
    for k, m in r["metrics"].items():
        if m is not None and (not isinstance(m, (int, float)) or not _finite(m)):
            bad.append(f"metrics.{k} must be a finite number or null")
    if not all(isinstance(t, (int, float)) and _finite(t) and t >= 0 for t in r["time_s"].values()):
        bad.append("time_s values must be finite non-negative numbers")
    return bad


def legacy_stats(r: dict, scenario: dict) -> dict:
    """Trial result -> the scenario-stats shape the harness already prices and scores (E = n_good / infra $)."""
    m, dur = r["metrics"], float(r["time_s"].get("measurement") or scenario["duration_s"])
    offered = int(m.get("offered") or 0)
    n_good = int(round((m.get("goodput_tps") or 0.0) * dur))
    err = float(m.get("error_fraction") or 0.0)
    n_failed = int(round(err * offered))
    return {
        "n_scheduled": offered, "n_good": n_good, "n_failed": n_failed,
        "n_late": max(0, offered - n_good - n_failed),
        "p50_ms": m.get("p50_ms"), "p95_ms": m.get("p95_ms"), "p99_ms": m.get("p99_ms"),
        "good_tps": m.get("goodput_tps") or 0.0, "slo_compliance": n_good / offered if offered else 0.0,
        "error_rate": err, "slo_met": bool(r["passed_targets"]), "duration_s": dur,
        "latency_cap_ms": scenario.get("latency_cap_ms"),
        # trial fields the loop may see (artifacts, mode, seeds, ids are dropped here)
        "status": r["status"], "score": r["score"].get("value"), "passed_targets": r["passed_targets"],
        "gates": r["gates"], "targets": r.get("targets") or {},
    }


class IntegratorBench:
    """Bench backend that runs every scenario as one integrator trial. Never raises: integrator failures become
    `infra_error` trials, charged like any started verification (refund/retry policy not decided yet)."""

    def __init__(self, integrator):
        self.integrator = integrator

    def run(self, spec: dict) -> dict:
        out = {"ok": True, "scenarios": {}, "trials": {}, "errors": [], "phases": {}, "machine_seconds": 0.0}
        per_trial_timeout = spec.get("timeout_s", 600) / max(1, len(spec["scenarios"]))
        gates_ok = True
        for sc in spec["scenarios"]:
            sid, ts = sc["id"], trial_spec(spec, sc, per_trial_timeout)
            try:
                r = self.integrator.run_trial(ts)
                problems = validate_trial_result(r)
            except Exception as e:  # a crashed integrator must not become an HTTP 500 for the loop
                r, problems = None, [f"integrator raised {type(e).__name__}: {e}"]
            if problems:
                r = {"schema_version": TRIAL_SCHEMA_VERSION, "trial_id": ts["trial_id"], "status": "infra_error",
                     "passed_targets": False, "score": {"value": None}, "gates": {}, "metrics": {},
                     "time_s": {}, "output": "", "invalid_result": problems}
                out["errors"].append(f"{sid}: infra_error: invalid trial result: " + "; ".join(problems)[:400])
                secs = per_trial_timeout  # unknown duration: charge the worst case, never under-meter
            else:
                secs = sum(r["time_s"].values()) if r["time_s"] else per_trial_timeout
                if r["status"] != "complete":
                    out["errors"].append(f"{sid}: {r['status']}: " + str(r.get("error") or "")[:400])
            out["machine_seconds"] += min(secs, per_trial_timeout)
            out["phases"][f"{sid}_s"] = secs
            out["trials"][sid] = r
            if r["status"] == "complete":
                out["scenarios"][sid] = legacy_stats(r, sc)
                gates_ok &= all(r["gates"].values())
            else:
                out["ok"] = False
                gates_ok = False
        out["invariant"] = {"ok": gates_ok}  # hidden eval: a failed gate (or no complete trial) is a G1-style fail
        return out


RUN_STATUS = {"ok": "complete", "artifact_error": "candidate_error", "infra_error": "infra_error",
              "timeout": "timeout"}
ERROR_RATE_GATE = 0.001  # G5


def resource_view(out: dict) -> dict | None:
    """Database container usage from cgroup counters (whole trial: data load, bundle load and load test)."""
    r = out.get("resources") or {}
    if r.get("cpu_usage_us") is None:
        return None
    peak = (r.get("memory_peak_bytes") or 0) / 2**20
    return {"tier_vcpu": r.get("vcpu"), "tier_mem_mib": r.get("mem_mib"), "cpu_s": round(r["cpu_usage_us"] / 1e6, 2),
            "peak_mem_mib": round(peak, 1),
            "peak_mem_pct": round(100 * peak / r["mem_mib"], 1) if r.get("mem_mib") else None,
            "oom_kills": r.get("oom_kills")}


def diagnostics_view(out: dict) -> dict | None:
    """Postgres server counters + log errors (cumulative over the trial, including data load)."""
    d = out.get("diagnostics")
    if not d:
        return None
    return {k: d[k] for k in ("database", "tables", "checkpoints", "wal_bytes", "log", "error") if k in d}


def run_output_text(out: dict, scenarios: list[str]) -> str:
    """Readable trace for verifiers that emit no `output`: phases, sizes, per-script latency, probes, checks."""
    ph = out.get("phases") or {}
    lines = ["[phases] " + ", ".join(f"{k} {v:.1f}s" for k, v in ph.items() if isinstance(v, (int, float)))]
    if "sut_bytes_after_load" in out:
        lines.append(f"[storage] sut schema {out['sut_bytes_after_load'] / 1e6:.1f} MB after load, "
                     f"{(out.get('sut_bytes_after_run') or 0) / 1e6:.1f} MB after run")
    for c in out.get("checks") or []:
        lines.append(f"[check] {c['id']} {c['name']}: {'ok' if c['passed'] else 'FAILED'} {c.get('detail') or ''}".rstrip())
    for sid in scenarios:
        st = (out.get("scenarios") or {}).get(sid)
        if not st:
            continue
        for name, b in (st.get("by_script") or {}).items():
            lines.append(f"[{sid} {name}] n {b.get('n_completed', b.get('n'))}, p50 {b.get('p50_ms')} ms, "
                         f"p99 {b.get('p99_ms')} ms, late {b.get('n_late', 0)}, failed {b.get('n_failed', 0)}")
        if st.get("tick"):
            t = st["tick"]
            lines.append(f"[{sid} tick] {t['n_completed']}/{t['n']} calls, p50 {t['p50_ms']} ms, max {t['max_ms']} ms")
        for k in ("probe", "settled"):
            if st.get(k):
                p = st[k]
                lines.append(f"[{sid} {k}] {p['fresh']}/{p['n']} feeds complete; missing {p['missing']}, wrong "
                             f"{p['wrong']}, dup {p['dup']}, misordered {p['misordered']}, unanswered {p['unanswered']}")
        # multitenant: per-op / per-tenant breakdown and proxy counters (no noisy-tenant label: measure it)
        for op, b in (st.get("by_op") or {}).items():
            lines.append(f"[{sid} op {op}] n {b.get('n_scheduled')}, good {b.get('n_good')}, p50 {b.get('p50_ms')} ms, "
                         f"p99 {b.get('p99_ms')} ms, rejected {b.get('n_rejected', 0)}, failed {b.get('n_failed', 0)}")
        for t, b in (st.get("by_tenant") or {}).items():
            lines.append(f"[{sid} tenant {t}] good {100 * (b.get('slo_compliance') or 0):.1f}% of {b.get('n_scheduled')}, "
                         f"cheap-op p99 {b.get('p99_cheap_ms')} ms, rejected {b.get('n_rejected', 0)}, "
                         f"failed {b.get('n_failed', 0)}")
        px = st.get("proxy") or {}
        if px:
            lines.append(f"[{sid} proxy] " + ", ".join(f"{k} {round(v, 3) if isinstance(v, float) else v}"
                                                      for k, v in px.items() if isinstance(v, (int, float))))
        for c in st.get("checks") or []:
            lines.append(f"[{sid} check] {c['id']} {c['name']} = {c.get('value')} (threshold {c.get('threshold')}): "
                         f"{'ok' if c['passed'] else 'FAILED'}")
    rv = resource_view(out)
    if rv:
        lines.append(f"[resources] db container: {rv['cpu_s']} CPU-s on {rv['tier_vcpu']} vCPU, peak memory "
                     f"{rv['peak_mem_mib']} MiB of {rv['tier_mem_mib']} ({rv['peak_mem_pct']}%), OOM kills {rv['oom_kills']}")
    d = out.get("diagnostics") or {}
    db = d.get("database") or {}
    if db:
        lines.append(f"[postgres] cache hit {db.get('cache_hit_pct')}%, commits {db.get('xact_commit')}, rollbacks "
                     f"{db.get('xact_rollback')}, deadlocks {db.get('deadlocks')}, temp files {db.get('temp_files')} "
                     f"({(db.get('temp_bytes') or 0) / 2**20:.1f} MiB), checkpoints {d.get('checkpoints')}, "
                     f"WAL {(d.get('wal_bytes') or 0) / 2**20:.1f} MiB")
    for t in (d.get("tables") or [])[:6]:
        lines.append(f"[table] {t['table']}: {t['bytes'] / 2**20:.1f} MiB, seq scans {t['seq_scan']} "
                     f"({t['seq_tup_read']} rows read), index scans {t['idx_scan']}, inserts {t['n_tup_ins']}, "
                     f"dead tuples {t['n_dead_tup']}")
    log = d.get("log") or {}
    if log.get("counts"):
        lines.append(f"[postgres log] {log['counts']}")
        lines += [f"[postgres log] {x}" for x in log.get("samples", [])[-4:]]
    lines += [f"[error] {e}" for e in out.get("errors") or []]
    plog = (out.get("policy_log") or "").strip()
    if plog:  # the candidate policy's own stderr (exceptions, prints): last, so output tails show it
        lines += [f"[policy log] {x}" for x in plog.splitlines()[-12:]]
    return "\n".join(lines)


def design_view(out: dict) -> dict | None:
    """Run-wide cost of a design-task candidate: precompute time and storage footprint (verify_run/1)."""
    ph = out.get("phases") or {}
    if "sut_bytes_after_load" not in out and "bundle_load_s" not in ph:
        return None
    return {"bundle_load_s": ph.get("bundle_load_s"), "data_load_s": ph.get("data_load_s"),
            "sut_mb_after_load": (out.get("sut_bytes_after_load") or 0) / 1e6,
            "sut_mb_after_run": (out.get("sut_bytes_after_run") or 0) / 1e6}


def run_view_fields(out: dict, scenarios: list[str], scores: dict[str, float]) -> dict:
    """Loop view for an `allocbench.verify_run/1` record (LocalDockerBench / worker output).
    `scores` = harness-computed 0..1 score per scenario (family.norm_score)."""
    status = RUN_STATUS.get(out.get("status"), "infra_error")
    sc = out.get("scenarios") or {}
    gates_failed, slos_failed, lines, vals = [], [], [], []
    for sid in scenarios:
        st = sc.get(sid)
        if st is None:
            lines.append(f"{sid}: {status} (no measurement)")
            vals.append(0.0)
            continue
        failed_checks = [c for c in st.get("checks", []) + out.get("checks", [])
                         if c.get("kind") == "gate" and c.get("passed") is False]
        gf = [f"{c['id']}:{c['name']}@{sid}" for c in failed_checks]
        has_g5 = any(c.get("name") == "error_rate" for c in st.get("checks", []))
        if not has_g5 and (st.get("error_rate") or 0) > ERROR_RATE_GATE:
            gf.append(f"G5:error_rate@{sid}")
        gates_failed += gf
        if not st.get("slo_met"):
            slos_failed.append(f"slo@{sid}")
        vals.append(scores.get(sid, 0.0))
        pct = st.get("p99_ms")
        by = st.get("by_script") or {}
        split = "".join(f", {k} p99 {v.get('p99_ms')} ms" for k, v in by.items())
        offered = max(st.get("n_offered") or 0, st.get("n_scheduled") or 0)
        lines.append(f"{sid}: score {vals[-1]:.4g}, on-time {100 * st['n_good'] / max(1, offered):.1f}% "
                     f"of {offered} offered, goodput {st['good_tps']:.1f} tps, p99 {pct} ms "
                     f"(cap {st.get('latency_cap_ms')}){split}, errors {100 * (st.get('error_rate') or 0):.2f}%, "
                     f"SLO {'MET' if st.get('slo_met') else 'MISSED'}, "
                     f"gates {'OK' if not gf else 'FAILED ' + ','.join(gf)}"
                     + "".join(f" [{c['name']} = {c.get('value')}, needs {c.get('threshold')}]"
                               for c in failed_checks if c.get("value") is not None))
    text = out.get("output") or run_output_text(out, scenarios)
    if len(text) > OUTPUT_CAP_CHARS:
        text = "...[truncated]\n" + text[-OUTPUT_CAP_CHARS:]
    ok = status == "complete"
    return {
        "schema": LOOP_VIEW_SCHEMA, "status": status,
        "resources": resource_view(out), "diagnostics": diagnostics_view(out),
        "passed": ok and not gates_failed and not slos_failed,
        "score": round(sum(vals) / len(vals), 6) if ok and vals and not gates_failed else 0.0,
        "gates_failed": gates_failed, "slos_failed": slos_failed, "targets_failed": slos_failed,
        "summary": " | ".join(lines), "output": text,
    }


def loop_view_fields(out: dict, scenarios: list[str]) -> dict:
    """The fields env.verify adds for a loop when the backend is an integrator (see verification_ideas.md §6)."""
    trials = out.get("trials") or {}
    gates_failed, targets_failed, lines, outputs, scores = [], [], [], [], []
    status = "complete"
    for sid in scenarios:
        r = trials.get(sid) or {"status": "infra_error", "gates": {}, "score": {}, "metrics": {}}
        if r["status"] != "complete" and status == "complete":
            status = r["status"]
        gates_failed += [f"{g}@{sid}" for g, ok in r.get("gates", {}).items() if not ok]
        targets_failed += [f"{t}@{sid}" for t, o in (r.get("targets") or {}).items()
                           if isinstance(o, dict) and o.get("passed") is False]
        v = r.get("score", {}).get("value")
        scores.append(float(v) if r["status"] == "complete" and v is not None else 0.0)
        m = r.get("metrics", {})
        if r["status"] == "complete":
            fails = [g for g, ok in r["gates"].items() if not ok]
            lines.append(f"{sid}: score {scores[-1]:.4g}, goodput {m.get('goodput_tps') or 0:.1f} tps, "
                         f"p99 {m.get('p99_ms') or 0:.1f} ms, errors {100 * (m.get('error_fraction') or 0):.2f}%, "
                         f"targets {'MET' if r['passed_targets'] else 'MISSED'}, "
                         f"gates {'OK' if not fails else 'FAILED ' + ','.join(fails)}")
        else:
            lines.append(f"{sid}: {r['status']}")
        if r.get("output"):
            outputs.append(f"--- {sid} ---\n{r['output']}")
    text = "\n".join(outputs)
    if len(text) > OUTPUT_CAP_CHARS:
        text = "...[truncated]\n" + text[-OUTPUT_CAP_CHARS:]
    score = 0.0 if gates_failed or not scores else sum(scores) / len(scores)
    return {
        "schema": LOOP_VIEW_SCHEMA,
        "status": status,
        "passed": status == "complete" and not gates_failed and not targets_failed
                  and all(trials.get(s, {}).get("passed_targets") for s in scenarios),
        "score": round(score, 6),
        "gates_failed": gates_failed,
        "targets_failed": targets_failed,
        "summary": " | ".join(lines),
        "output": text,
    }
