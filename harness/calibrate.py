"""SLO calibration for q (README 'SLO calibration'): measure E_default and E_ref on the hidden protocol.

E_default: the card's default (stock config; design tasks: the default bundle) on the default tier.
E_ref:     design tasks: the card's reference bundle (policy tasks: reference_policy + reference_config), best tier; knob tasks: needs an expert/BO config (not here).
Uses the SAME sealed seeds as incumbent hidden evals (same salt), so q is comparable. Writes
<runs>/_calibration/<task>.json; the report reads it when the card's `reference` is still null.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from envs.postgres import family
from harness import REPO_ROOT
from harness.env_service import HiddenEvaluator


def calibrate(bench, prices, task: dict, salt: str, runs_root: Path, repeats: int | None = None) -> dict:
    task = {**task, "hidden_eval": {**task["hidden_eval"], **({"repeats": repeats} if repeats else {})}}
    hidden = HiddenEvaluator(bench, prices, salt, max_workers=1)
    t0 = time.time()
    default = hidden.evaluate_config(task, {}, task["default_tier"])
    out = {"task_id": task["id"], "protocol": task["hidden_eval"], "salt_sha": hashlib.sha256(salt.encode()).hexdigest()[:12],
           "default": {"tier": task["default_tier"], **_brief(default)}, "reference": {}}
    if family.is_design(task) or family.is_policy(task):
        cand = task["candidate"]
        ref_path = str((REPO_ROOT / cand["reference_bundle" if family.is_design(task) else "reference_policy"]).resolve())
        for tier in task["tiers"]:
            ref_cfg, bad = family.check_gates(cand.get("reference_config") or {}, tier, task)
            if bad:
                raise ValueError(f"reference_config fails gates on {tier}: {bad}")
            out["reference"][tier] = _brief(hidden.evaluate_config(task, ref_cfg, tier, bundle_path=ref_path))
    sids = task["scenarios"]
    out["E_default"] = {s: out["default"]["E"][s] for s in sids}
    out["E_ref"] = {s: max((r["E"][s] for r in out["reference"].values()), default=None) for s in sids}
    out["ref_tier"] = {s: max(out["reference"], key=lambda t: out["reference"][t]["E"][s]) if out["reference"] else None
                       for s in sids}
    out["machine_seconds"] = default["machine_seconds"] + sum(r["machine_seconds"] for r in out["reference"].values())
    out["wall_s"] = time.time() - t0
    d = Path(runs_root) / "_calibration"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{task['id']}.json").write_text(json.dumps(out, indent=2, default=str))
    return out


def _brief(ev: dict) -> dict:
    return {"E": {s: v["E"] for s, v in ev["scenarios"].items()},
            "E_repeats": {s: v["E_repeats"] for s, v in ev["scenarios"].items()},
            "score": {s: v.get("score") for s, v in ev["scenarios"].items()},
            "invariant_ok": {s: v["invariant_ok"] for s, v in ev["scenarios"].items()},
            "infra_error": any(v.get("infra_error") for v in ev["scenarios"].values()),
            "machine_seconds": ev["machine_seconds"]}


def find_calibration(start: Path, task_id: str) -> dict | None:
    for d in [Path(start).resolve(), *Path(start).resolve().parents]:
        p = d / "_calibration" / f"{task_id}.json"
        if p.exists():
            return json.loads(p.read_text())
    return None
