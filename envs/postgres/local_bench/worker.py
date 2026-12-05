"""Run trusted pgbench workloads against the disposable database over TCP."""

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from pglog import parse_files, scenario_stats


INVARIANT_SQL = """
select (select coalesce(sum(abalance), 0) from pgbench_accounts),
       (select coalesce(sum(tbalance), 0) from pgbench_tellers),
       (select coalesce(sum(bbalance), 0) from pgbench_branches),
       (select coalesce(sum(delta), 0) from pgbench_history)
"""


def run(*command):
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def run_load(spec, scenario, duration, seed, log=None):
    command = [
        "pgbench", f"--random-seed={seed}", "-n", "-M", "prepared",
        "-b", "tpcb-like", "-c", str(spec["clients"]), "-j", str(spec["jobs"]),
        "-s", str(spec["scale"]), "-R", str(scenario["rate_tps"]), "-T", str(duration),
    ]
    if log is not None:
        command.extend(["-l", "--log-prefix", str(log), "-L", str(scenario["latency_cap_ms"])])
    run(*command)


def verify(spec):
    result = {"ok": False, "status": "infra_error", "scenarios": {}, "phases": {},
              "checks": [], "invariant": None, "errors": []}
    started = time.monotonic()
    phase = "seed"
    try:
        run("pgbench", "-i", "-q", "-s", str(spec["scale"]))
        result["phases"]["data_load_s"] = time.monotonic() - started
        with tempfile.TemporaryDirectory() as logs:
            for index, scenario in enumerate(spec["scenarios"]):
                scenario_id = scenario["id"]
                seed = spec["seed"] + 101 * index
                if spec["warmup_s"]:
                    phase = f"{scenario_id} warmup"
                    phase_started = time.monotonic()
                    run_load(spec, scenario, spec["warmup_s"], seed + 7919)
                    result["phases"][f"{scenario_id}_warmup_s"] = time.monotonic() - phase_started

                phase = f"{scenario_id} measurement"
                phase_started = time.monotonic()
                prefix = Path(logs) / str(index)
                run_load(spec, scenario, scenario["duration_s"], seed, prefix)
                entries = parse_files(str(prefix))
                if not entries:
                    raise ValueError("missing transaction observations")
                stats = scenario_stats(entries, scenario["duration_s"], scenario["latency_cap_ms"],
                                       scenario.get("percentile", 99))
                result["phases"][f"{scenario_id}_s"] = time.monotonic() - phase_started

                phase = f"{scenario_id} correctness"
                sums = [int(value) for value in run("psql", "-X", "-At", "-F", " ", "-v",
                                                    "ON_ERROR_STOP=1", "-c", INVARIANT_SQL).split()]
                if len(sums) != 4:
                    raise ValueError("balance check did not return four values")
                passed = len(set(sums)) == 1
                stats["checks"] = [{
                    "id": "G1", "kind": "gate", "name": "balance_invariant",
                    "passed": passed, "value": None, "threshold": None, "unit": None,
                    "detail": "account, teller, and branch balances must match history",
                }]
                result["scenarios"][scenario_id] = stats
                previous = result["invariant"]
                result["invariant"] = {"ok": passed and (previous is None or previous["ok"]),
                                       "sums": sums}
        result.update(ok=True, status="ok")
    except subprocess.CalledProcessError as error:
        result["status"] = "artifact_error"
        result["errors"].append(f"{phase}: subprocess exited {error.returncode}")
    except (OSError, ValueError) as error:
        result["errors"].append(f"{phase}: {type(error).__name__}")
    result["machine_seconds"] = time.monotonic() - started
    return result


def task_verifier(workload):
    """Design tasks ship their own verify.py under tasks/<workload>/."""
    import importlib.util
    path = Path(__file__).resolve().parent / "tasks" / workload / "verify.py"
    module_spec = importlib.util.spec_from_file_location(f"task_{workload}", path)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module.verify


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec", required=True)
    args = parser.parse_args()
    spec = json.loads(args.spec)
    if spec.get("workload") == "fanout":
        # The candidate bundle arrives on stdin so its size is not limited by argv.
        output = task_verifier("fanout")(spec, sys.stdin.read())
    elif spec.get("workload") == "multitenant":
        # The candidate policy is already inside the proxy container; nothing arrives on stdin.
        output = task_verifier("multitenant")(spec)
    else:
        output = verify(spec)
    print(json.dumps(output, allow_nan=False))
