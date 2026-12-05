"""Local verification and recorded-demo commands for the AllocBench CLI."""

from __future__ import annotations

import json
from pathlib import Path

from envs.postgres import family
from harness import REPO_ROOT
from harness.local_trials import candidate_result, git_rev


SUITE = REPO_ROOT / "analysis/suites/dev.json"
SMOKE = REPO_ROOT / "envs/postgres/local_bench/smoke.json"


def load_suite():
    return json.loads(SUITE.read_text())["tasks"]


def write_json(data, output=None):
    text = json.dumps(data, indent=2, allow_nan=False) + "\n"
    if output is None:
        print(text, end="")
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text)


def tasks_command(args):
    suite = {task["task_id"]: task for task in load_suite()}
    rows = []
    for task_id in family.list_tasks():
        card = family.load_task(task_id)
        local = suite.get(task_id)
        rows.append({
            "id": task_id,
            "workload": card["workload"],
            "split": card["split"],
            "candidate_kind": card.get("candidate", {}).get("kind", "postgres_config"),
            "variants": list(local["variants"]) if local else [],
            "candidates": [entry["name"] for entry in local["candidates"]] if local else [],
        })
    if args.json:
        write_json(rows)
    else:
        for row in rows:
            print(f"{row['id']:<16} {row['workload']:<12} {row['split']:<8} {row['candidate_kind']}")
            if row["candidates"]:
                print(f"  variants: {', '.join(row['variants'])}  |  candidates: {', '.join(row['candidates'])}")
    return 0


def verify_command(args):
    from envs.postgres.local_runner import LocalDockerBench, load_spec

    bench = LocalDockerBench()
    if args.task:
        task = next((entry for entry in load_suite() if entry["task_id"] == args.task), None)
        if task is None:
            raise ValueError(f"{args.task}: no named local trials; see 'allocbench tasks' or use --spec")
        candidates = {entry["name"]: entry for entry in task["candidates"]}
        if args.candidate not in candidates:
            raise ValueError(f"choose --candidate from {', '.join(candidates)}")
        variants = task["variants"]
        variant = args.variant if args.variant is not None else next(iter(variants))
        if variant not in variants:
            raise ValueError(f"choose --variant from {', '.join(variants)}")
        seed = args.seed if args.seed is not None else task["seeds"][0]
        result = candidate_result(bench, task, variant, seed, candidates[args.candidate], git_rev())
    else:
        if any(value is not None for value in (args.candidate, args.variant, args.seed)):
            raise ValueError("--candidate, --variant, and --seed are options for --task")
        result = bench.run(load_spec(SMOKE if args.smoke else args.spec))
    if args.output is not None:
        write_json(result, args.output)
    write_json(result)
    return 0 if result["ok"] else 1


def recorded_demo(suite, records_root):
    tasks = []
    for task in suite:
        task_id = task["task_id"]
        baseline = next(entry["name"] for entry in task["candidates"] if entry["role"] == "default")
        workloads = []
        for variant in task["variants"]:
            for seed in task["seeds"]:
                trials = []
                for candidate in task["candidates"]:
                    name = candidate["name"]
                    source = Path(task_id) / name / f"{variant}_seed{seed}.json"
                    path = records_root / source
                    if not path.is_file():
                        continue
                    record = json.loads(path.read_text())
                    if not record.get("ok") or len(record.get("scenarios", {})) != 1:
                        continue
                    scenario = next(iter(record["scenarios"].values()))
                    checks = scenario.get("checks", [])
                    quiet = next((item for item in checks if item["name"] == "min_quiet_tenant_compliance"), None)
                    trials.append({
                        "candidate": name,
                        "tier": record["meta"]["tier"],
                        "seconds": scenario["duration_s"],
                        "p99_ms": scenario["p99_ms"],
                        "goodput_tps": scenario["good_tps"],
                        "gate_passed": (record.get("invariant") or {}).get("ok"),
                        "slo_met": scenario["slo_met"],
                        "quiet_compliance": quiet["value"] if quiet else None,
                        "quiet_target": quiet["threshold"] if quiet else None,
                        "source": (Path("results/local") / source).as_posix(),
                    })
                if len(trials) > 1 and any(entry["candidate"] == baseline for entry in trials):
                    workloads.append({"variant": variant, "seed": seed, "trials": trials})
        if workloads:
            tasks.append({"id": task_id, "workload": task["spec"]["workload"],
                          "baseline": baseline, "workloads": workloads})
    return {"schema": "recursiveeval.recorded_demo/1", "tasks": tasks}


def demo_command(args):
    result = recorded_demo(load_suite(), REPO_ROOT / "results/local")
    if not result["tasks"]:
        raise ValueError("no completed comparison pairs found in results/local")
    write_json(result, args.output)
    return 0


def add_commands(subparsers):
    tasks = subparsers.add_parser("tasks", help="list tasks and available local demonstration candidates")
    tasks.add_argument("--json", action="store_true", help="print machine-readable task metadata")
    tasks.set_defaults(local_handler=tasks_command)

    verify = subparsers.add_parser("verify", help="run one real local Docker verification without a model")
    source = verify.add_mutually_exclusive_group(required=True)
    source.add_argument("--smoke", action="store_true", help="run the bundled three-second Postgres smoke trial")
    source.add_argument("--task", help="named local trial from 'allocbench tasks'")
    source.add_argument("--spec", type=Path, help="path to a resolved trial JSON file")
    verify.add_argument("--candidate", help="candidate name for a named task")
    verify.add_argument("--variant", help="workload variant; defaults to the task's first variant")
    verify.add_argument("--seed", type=int, help="nonnegative seed; defaults to the suite seed")
    verify.add_argument("--output", type=Path, help="also save the full JSON result here")
    verify.set_defaults(local_handler=verify_command)

    demo = subparsers.add_parser("export-demo", help="export recorded trial pairs for the GitHub Pages demo")
    demo.add_argument("--output", type=Path, help="write the export to a file instead of stdout")
    demo.set_defaults(local_handler=demo_command)
