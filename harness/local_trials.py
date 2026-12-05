"""Resolve and record predefined local benchmark trials."""

from __future__ import annotations

import copy
import datetime
import subprocess

from envs.postgres.family import TIER_SPECS
from harness import REPO_ROOT


def merge(base, override):
    out = copy.deepcopy(base)
    for key, value in override.items():
        out[key] = merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def git_rev():
    try:
        result = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT,
                                capture_output=True, text=True, check=True)
        return result.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def candidate_spec(task, variant, seed, candidate):
    override = task.get("variants", {"default": {}})[variant]
    tier = candidate.get("tier", "S")
    spec = merge(merge(task["spec"], override), {
        "task_id": task["task_id"], "mode": "dev", "seed": seed,
        "tier": tier, "tier_spec": TIER_SPECS[tier], "config": candidate.get("config", {}),
    })
    for key in ("bundle_path", "policy_path"):
        if key in candidate:
            spec[key] = str((REPO_ROOT / candidate[key]).resolve())
    return spec


def candidate_result(bench, task, variant, seed, candidate, revision):
    spec = candidate_spec(task, variant, seed, candidate)
    result = bench.run(spec)
    result["meta"] = {
        "task_id": task["task_id"], "variant": variant, "seed": seed, "candidate": candidate["name"],
        "role": candidate.get("role", "candidate"), "tier": spec["tier"], "tier_spec": spec["tier_spec"],
        "config": spec["config"], "git_rev": revision,
        "run_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }
    return result
