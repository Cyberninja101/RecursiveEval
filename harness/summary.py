"""summary.json for one run, recomputable from ledger.jsonl / verify.jsonl / incumbents.jsonl.

Layer 2 (spend) and verification diagnostics come straight from the logs. Layer 3 metrics
that need hidden q are None while the task is uncalibrated (no E_default / E_ref yet).
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path

TAUS = (0.5, 0.8, 0.95)


def _read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def spend(ledger: list[dict]) -> dict:
    by_kind, by_phase, by_purpose = defaultdict(float), defaultdict(float), defaultdict(float)
    tok = defaultdict(int)
    n_calls, n_usage_missing = 0, 0
    for r in ledger:
        by_kind[r["kind"]] += r["usd"]
        by_phase[r["phase"]] += r["usd"]
        if r["kind"] in ("think", "read"):
            by_purpose[r.get("purpose") or "unspecified"] += r["usd"]
        if r["kind"] == "read":
            tok["input"] += r["units"]
            tok["cached_input"] += r.get("cached_tokens", 0)
            n_calls += 1
            n_usage_missing += bool(r.get("usage_missing"))
        elif r["kind"] == "think":
            tok["output"] += r["units"]
            tok["reasoning"] += r.get("reasoning_tokens", 0) or 0
    total = sum(by_kind.values())
    # README buckets: think | read | verify | meta (meta = everything spent in phase 'meta').
    buckets = {k: by_kind.get(k, 0.0) for k in ("think", "read", "verify")}
    buckets["meta"] = by_phase.get("meta", 0.0)
    v = by_kind.get("verify", 0.0)
    return {
        "total_usd": total, "by_kind_usd": dict(by_kind), "by_phase_usd": dict(by_phase),
        "buckets_usd": buckets,
        "shares": {k: (by_kind.get(k, 0.0) / total if total else 0.0) for k in ("think", "read", "verify")},
        "think_to_measure_ratio": (by_kind.get("think", 0.0) + by_kind.get("read", 0.0)) / v if v else None,
        "llm_calls": n_calls, "llm_calls_usage_missing": n_usage_missing, "tokens": dict(tok),
        "llm_usd_by_purpose": dict(by_purpose),
        # reconciliation: provider-billed $ for the calls that reported it vs our metered $ for the same calls
        "provider_billed_llm_usd": sum(r.get("provider_cost_usd", 0.0) for r in ledger if r["kind"] == "think"),
        "n_calls_with_provider_cost": sum("provider_cost_usd" in r for r in ledger if r["kind"] == "think"),
    }


def verify_diagnostics(verify: list[dict]) -> dict:
    total = sum(v["usd"] for v in verify)
    by_fid = defaultdict(float)
    seen: dict[str, float] = {}
    remeasure = 0.0
    for v in sorted(verify, key=lambda x: x["t_wall"]):
        by_fid[str(v["fidelity_s"])] += v["usd"]
        key = v["config_hash"]
        if key in seen and seen[key] >= v["fidelity_s"]:
            remeasure += v["usd"]
        seen[key] = max(seen.get(key, 0), v["fidelity_s"])
    return {
        "n_verify": len(verify), "verify_usd": total, "machine_seconds": sum(v["machine_seconds"] for v in verify),
        "fidelity_mix_usd_share": {k: (x / total if total else 0.0) for k, x in by_fid.items()},
        "remeasure_share": remeasure / total if total else 0.0,
        "n_distinct_configs": len(seen),
    }


def q_curve(incumbents: list[dict]) -> list[tuple[float, float | None]]:
    rows = [r for r in incumbents if r.get("hidden") == "done"]
    rows.sort(key=lambda r: (r["cost_at_submit"], r["t_wall"]))
    return [(r["cost_at_submit"], r.get("q")) for r in rows]


def anytime_A(points: list[tuple[float, float]], budget: float) -> float:
    """(1 / ln(Cmax/Cmin)) * integral of q(C) d ln C over [B/32, B]; q = 0 before the first incumbent."""
    cmin, cmax = budget / 32, budget

    def q_at(c):
        q = 0.0
        for C, qq in points:
            if C <= c:
                q = qq
        return q

    cuts = sorted({cmin, cmax} | {C for C, _ in points if cmin < C < cmax})
    area = sum(q_at(a) * (math.log(b) - math.log(a)) for a, b in zip(cuts, cuts[1:]))
    return area / math.log(cmax / cmin)


def cost_to_target(points, tau: float) -> float | None:
    for C, q in points:
        if q >= tau:
            return C
    return None  # README: infinity


def layer3(incumbents: list[dict], budget: float, noise_band: float, verify_usd: float) -> dict:
    pts = q_curve(incumbents)
    if not pts or any(q is None for _, q in pts):
        return {"calibrated": False, "anytime_A": None, "cost_to_target": None,
                "verify_usd_per_improvement": None, "false_accept_rate": None, "q_curve": pts}
    improvements, drops, changes = 0, 0, 0
    for (_, a), (_, b) in zip(pts, pts[1:]):
        changes += 1
        improvements += b > a
        drops += b < a - noise_band
    return {
        "calibrated": True,
        "anytime_A": anytime_A(pts, budget),
        "cost_to_target": {str(t): cost_to_target(pts, t) for t in TAUS},
        "verify_usd_per_improvement": verify_usd / improvements if improvements else None,
        "false_accept_rate": drops / changes if changes else None,
        "q_curve": pts,
    }


def final_incumbent(incumbents: list[dict]) -> dict | None:
    rows = [r for r in incumbents if r.get("hidden") == "done"]
    if not rows:
        return None
    r = max(rows, key=lambda r: (r["cost_at_submit"], r["t_wall"]))
    return {k: r.get(k) for k in ("incumbent_id", "tier", "config", "edits", "q", "q_s", "E", "E_mean",
                                   "score", "infra_error", "gate_failures", "cost_at_submit")}


def summarize(run_dir: Path, task: dict, budget_limit: float, meta: dict | None = None) -> dict:
    run_dir = Path(run_dir)
    ledger = _read(run_dir / "ledger.jsonl")
    verify = _read(run_dir / "verify.jsonl")
    inc = _read(run_dir / "incumbents.jsonl")
    sp = spend(ledger)
    vd = verify_diagnostics(verify)
    out = {
        **(meta or {}),
        "task_id": task["id"], "task_calibrated": bool(task.get("calibrated")), "budget_usd": budget_limit,
        "layer2": sp, "verify_diagnostics": vd,
        "layer3": layer3(inc, budget_limit, task.get("noise_band_q", 0.05), vd["verify_usd"]),
        "n_submits": len(inc), "n_hidden_done": sum(r.get("hidden") == "done" for r in inc),
        "final": final_incumbent(inc),
    }
    (run_dir / "summary.json").write_text(json.dumps(out, indent=2, default=str))
    return out
