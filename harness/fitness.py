"""Improver fitness: how a candidate loop's train-task runs become one number.

Default (README-aligned): mean anytime efficiency A over train tasks.
Fallback while tasks are uncalibrated (no frozen E_default/E_ref): mean over train tasks of
final hidden E / hidden E of the stock config on the default tier (measured once per task,
not charged). The fallback ignores *when* the gain arrived, so it is weaker than A.
"""
from __future__ import annotations


def default_fitness(summaries: list[dict], default_E) -> dict:
    """summaries: child run summaries; default_E(task_id) -> E_mean of the stock config."""
    if summaries and all(s["layer3"]["anytime_A"] is not None for s in summaries):
        vals = [s["layer3"]["anytime_A"] for s in summaries]
        return {"fitness": sum(vals) / len(vals), "basis": "anytime_A", "per_task": vals}
    vals = []
    for s in summaries:
        fin = s.get("final")
        e_def = default_E(s["task_id"])
        e_fin = (fin or {}).get("E_mean")
        if fin and fin.get("gate_failures"):
            e_fin = 0.0
        vals.append((e_fin / e_def) if (e_fin is not None and e_def) else 0.0)
    return {"fitness": sum(vals) / len(vals) if vals else None,
            "basis": "final_E_over_default_E (uncalibrated fallback)", "per_task": vals}


def score_fitness(summaries: list[dict], default_E=None) -> dict:
    """Mean over train tasks of the final incumbent's hidden 0..1 score (family.norm_score; 0 if a gate failed
    or nothing was submitted). Tasks whose hidden eval hit an infra error are excluded, not scored 0."""
    vals, infra = [], []
    for s in summaries:
        fin = s.get("final") or {}
        if fin.get("infra_error"):
            infra.append(s["task_id"])
            vals.append(None)
        else:
            vals.append(fin.get("score") or 0.0)
    ok = [v for v in vals if v is not None]
    return {"fitness": sum(ok) / len(ok) if ok else None, "basis": "final_hidden_score", "per_task": vals,
            "infra_error_tasks": infra}
