"""Run a suite of candidates through the local Docker runner and save one JSON per trial.

    python3 -m analysis.run_local analysis/suites/dev.json [--force] [--only TASK_ID]

A suite lists tasks, each with a base spec, named variants (spec overrides, e.g. the noisy mode),
seeds, and candidates. Every candidate has a role: "default" (sets E_default), "reference" (sets
E_ref) or anything else. Results land in <results_dir>/<task>/<candidate>/<variant>_seed<k>.json
with a "meta" block the leaderboard reads. Existing results are skipped unless --force.
"""
from __future__ import annotations

import argparse
import copy
import datetime
import json
import subprocess
import sys
import time
from pathlib import Path

from envs.postgres.local_runner import LocalDockerBench

ROOT = Path(__file__).resolve().parent.parent
TIER_SPECS = {"S": {"vcpu": 1, "mem_mib": 1024}, "M": {"vcpu": 2, "mem_mib": 2048}, "L": {"vcpu": 4, "mem_mib": 4096}}


def merge(base, override):
    out = copy.deepcopy(base)
    for key, value in override.items():
        out[key] = merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def git_rev():
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("suite", type=Path)
    parser.add_argument("--force", action="store_true", help="rerun trials that already have results")
    parser.add_argument("--only", help="run one task id")
    args = parser.parse_args()
    suite = json.loads(args.suite.read_text())
    out_root = ROOT / suite.get("results_dir", "results/local")
    bench, rev = LocalDockerBench(), git_rev()
    for task in suite["tasks"]:
        if args.only and task["task_id"] != args.only:
            continue
        for variant, override in task.get("variants", {"default": {}}).items():
            for seed in task["seeds"]:
                for cand in task["candidates"]:
                    path = out_root / task["task_id"] / cand["name"] / f"{variant}_seed{seed}.json"
                    if path.exists() and not args.force:
                        print(f"skip  {path.relative_to(ROOT)}")
                        continue
                    tier = cand.get("tier", "S")
                    spec = merge(merge(task["spec"], override), {
                        "task_id": task["task_id"], "mode": "dev", "seed": seed,
                        "tier": tier, "tier_spec": TIER_SPECS[tier], "config": cand.get("config", {})})
                    for key in ("bundle_path", "policy_path"):
                        if key in cand:
                            spec[key] = str((ROOT / cand[key]).resolve())
                    started = time.monotonic()
                    result = bench.run(spec)
                    result["meta"] = {
                        "task_id": task["task_id"], "variant": variant, "seed": seed, "candidate": cand["name"],
                        "role": cand.get("role", "candidate"), "tier": tier, "tier_spec": TIER_SPECS[tier],
                        "config": cand.get("config", {}), "git_rev": rev,
                        "run_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(result, indent=1, allow_nan=False))
                    gates = (result.get("invariant") or {}).get("ok")
                    print(f"done  {task['task_id']} {variant} seed{seed} {cand['name']:12} status={result['status']} "
                          f"gates={gates} ({time.monotonic() - started:.0f}s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
