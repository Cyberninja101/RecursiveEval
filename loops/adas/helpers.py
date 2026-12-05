"""Small helpers exposed to tuning-loop code (documented in the meta prompt)."""
from __future__ import annotations

import json

from loops.adas.agent_base import Info, extract_json


def _content(x):
    return x.content if isinstance(x, Info) else x


def to_dict(x) -> dict:
    """Info / JSON string / dict -> dict ({} if unparseable)."""
    x = _content(x)
    if isinstance(x, dict):
        return x
    try:
        v = extract_json(str(x))
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}


def to_list(x) -> list:
    """Info / JSON string / list -> list ([] if unparseable)."""
    x = _content(x)
    if isinstance(x, list):
        return x
    s = str(x).strip()
    try:
        v = json.loads(s)
    except ValueError:
        a, b = s.find("["), s.rfind("]")
        try:
            v = json.loads(s[a:b + 1]) if a != -1 and b > a else []
        except ValueError:
            v = []
    if isinstance(v, dict):
        v = next((x for x in v.values() if isinstance(x, list)), [v])
    return v if isinstance(v, list) else []


def score(verify_result: dict) -> float:
    """The number to maximize. Integrator results carry it (0 if any gate failed); otherwise the mean dev
    SLO efficiency E (good transactions per infra $) across the verified scenarios."""
    if "score" in (verify_result or {}):
        return float(verify_result["score"] or 0.0)
    res = (verify_result or {}).get("results") or {}
    if not res:
        return 0.0
    return sum(r.get("E_dev", 0.0) for r in res.values()) / len(res)


def slo_ok(verify_result: dict) -> bool:
    if "passed" in (verify_result or {}):
        return bool(verify_result["passed"])
    res = (verify_result or {}).get("results") or {}
    return bool(res) and all(r.get("slo_met") for r in res.values())


def brief(verify_result: dict) -> dict:
    """Compact view of a verification result, for putting into prompts."""
    if "schema" in verify_result:  # integrator-backed result: the harness already summarized it
        return {"score": verify_result.get("score"), "passed": verify_result.get("passed"),
                "status": verify_result.get("status"), "gates_failed": verify_result.get("gates_failed", []),
                "targets_failed": verify_result.get("targets_failed", []),
                "summary": verify_result.get("summary", ""),
                "output_tail": (verify_result.get("output") or "")[-400:],
                "usd_charged": round(verify_result.get("usd_charged", 0.0), 5),
                "budget_remaining_usd": round(verify_result.get("budget", {}).get("remaining_usd", 0.0), 4),
                "errors": verify_result.get("errors", [])[:2]}
    keep = ("E_dev", "good_tps", "p99_ms", "slo_compliance", "slo_met", "error_rate", "n_skipped", "n_failed")
    return {"usd_charged": round(verify_result.get("usd_charged", 0.0), 5),
            "budget_remaining_usd": round(verify_result.get("budget", {}).get("remaining_usd", 0.0), 4),
            "results": {s: {k: (round(v, 4) if isinstance(v, float) else v) for k, v in r.items() if k in keep}
                        for s, r in (verify_result.get("results") or {}).items()},
            "errors": verify_result.get("errors", [])[:2]}
