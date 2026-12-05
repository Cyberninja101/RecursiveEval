"""Run a suite of candidates through the local Docker runner and save one JSON per trial.

    python3 -m analysis.run_local analysis/suites/dev.json [--force] [--only TASK_ID]

A suite lists tasks, each with a base spec, named variants (spec overrides, e.g. the noisy mode),
seeds, and candidates. Every candidate has a role: "default" (sets E_default), "reference" (sets
E_ref) or anything else. Results land in <results_dir>/<task>/<candidate>/<variant>_seed<k>.json
with a "meta" block the leaderboard reads. Existing results are skipped unless --force.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from envs.postgres.local_runner import LocalDockerBench
from harness import REPO_ROOT
from harness.local_trials import candidate_result, git_rev


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("suite", type=Path)
    parser.add_argument("--force", action="store_true", help="rerun trials that already have results")
    parser.add_argument("--only", help="run one task id")
    args = parser.parse_args()
    suite = json.loads(args.suite.read_text())
    out_root = REPO_ROOT / suite.get("results_dir", "results/local")
    bench, rev = LocalDockerBench(), git_rev()
    for task in suite["tasks"]:
        if args.only and task["task_id"] != args.only:
            continue
        for variant in task.get("variants", {"default": {}}):
            for seed in task["seeds"]:
                for cand in task["candidates"]:
                    path = out_root / task["task_id"] / cand["name"] / f"{variant}_seed{seed}.json"
                    if path.exists() and not args.force:
                        print(f"skip  {path.relative_to(REPO_ROOT)}")
                        continue
                    started = time.monotonic()
                    result = candidate_result(bench, task, variant, seed, cand, rev)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(result, indent=1, allow_nan=False))
                    gates = (result.get("invariant") or {}).get("ok")
                    print(f"done  {task['task_id']} {variant} seed{seed} {cand['name']:12} status={result['status']} "
                          f"gates={gates} ({time.monotonic() - started:.0f}s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
