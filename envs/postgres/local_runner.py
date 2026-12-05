"""Local Docker backend for the resolved Postgres verification spec."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import subprocess
import threading
import time
import uuid

from envs.postgres import knobs


POSTGRES_IMAGE = "postgres:17-bookworm@sha256:1eff563f6c868b9b433566e9f3cf6e5c79fbd3b95bf70ec7277d376cdbfc50d7"
POSTGRES_DIR = Path(__file__).resolve().parent
SCHEMA = "allocbench.verify_run/1"
TRIAL_LABEL = "io.recursiveeval.trial"
_RUNNER_LOCK = threading.Lock()


def docker(*args, timeout=10, env=None, check=True):
    return subprocess.run(["docker", *args], timeout=timeout, env=env, check=check,
                          capture_output=True, text=True)


def integer(value, name, *, minimum=1, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def validate(spec):
    if not isinstance(spec, dict):
        raise ValueError("spec must be a JSON object")
    if spec.get("workload") != "W1":
        raise ValueError("the local backend currently supports the W1 pgbench workload")
    if spec.get("faults") or spec.get("bundle_path"):
        raise ValueError("fault schedules and SQL bundles are unavailable in the local backend")
    for name in ("tier_spec", "loadgen_spec"):
        limits = spec.get(name)
        if not isinstance(limits, dict):
            raise ValueError(f"{name} must contain CPU and memory limits")
        integer(limits.get("vcpu"), f"{name}.vcpu")
        integer(limits.get("mem_mib"), f"{name}.mem_mib")
    for name in ("scale", "clients", "jobs"):
        integer(spec.get(name), name)
    if spec["jobs"] > spec["clients"]:
        raise ValueError("jobs cannot exceed clients")
    integer(spec.get("warmup_s"), "warmup_s", minimum=0)
    integer(spec.get("seed"), "seed", minimum=0, maximum=2**63 - 1_000_000)
    timeout = spec.get("timeout_s")
    if type(timeout) not in (int, float) or not 0 < timeout <= 3600:
        raise ValueError("timeout_s must be above zero and at most 3600")
    scenarios = spec.get("scenarios")
    if not isinstance(scenarios, list) or not 1 <= len(scenarios) <= 20:
        raise ValueError("scenarios must contain one to twenty steady-load scenarios")
    ids = set()
    for scenario in scenarios:
        if not isinstance(scenario, dict):
            raise ValueError("each scenario must be a JSON object")
        scenario_id = scenario.get("id")
        if not isinstance(scenario_id, str) or not scenario_id or scenario_id in ids:
            raise ValueError("each scenario needs a unique non-empty id")
        ids.add(scenario_id)
        if set(scenario) - {"id", "rate_tps", "duration_s", "latency_cap_ms", "percentile"}:
            raise ValueError(f"{scenario_id}: only steady-load scenarios are supported")
        for name in ("rate_tps", "duration_s", "latency_cap_ms"):
            integer(scenario.get(name), f"{scenario_id}.{name}")
        percentile = scenario.get("percentile", 99)
        if type(percentile) not in (int, float) or not 0 < percentile <= 100:
            raise ValueError(f"{scenario_id}.percentile must be in (0, 100]")

    config = spec.get("config", {})
    if not isinstance(config, dict):
        raise ValueError("config must be a JSON object")
    for name, value in config.items():
        if name in knobs.FIXED and value != knobs.FIXED[name]:
            raise ValueError(f"{name} must remain {knobs.FIXED[name]}")
        if name not in knobs.FIXED and type(value) is float and not math.isfinite(value):
            raise ValueError(f"{name} must be finite")
    tunable = {name: value for name, value in config.items() if name not in knobs.FIXED}
    normalized, violations = knobs.check_and_normalize(tunable, spec["tier_spec"]["mem_mib"])
    if violations:
        raise ValueError("; ".join(violations))
    return {**normalized, **knobs.FIXED}


def failure(status, error):
    return {"schema": SCHEMA, "ok": False, "status": status, "machine_seconds": 0.0,
            "scenarios": {}, "phases": {}, "checks": [], "invariant": None,
            "errors": [error[:500]]}


def prepare_images():
    files = ("local_bench/Dockerfile", "local_bench/worker.py", "bench/pglog.py")
    fingerprint = hashlib.sha256(POSTGRES_IMAGE.encode())
    for file in files:
        fingerprint.update((POSTGRES_DIR / file).read_bytes())
    verifier = f"recursiveeval-local-verifier:{fingerprint.hexdigest()[:16]}"
    if docker("image", "inspect", POSTGRES_IMAGE, check=False).returncode:
        docker("pull", POSTGRES_IMAGE, timeout=300)
    if docker("image", "inspect", verifier, check=False).returncode:
        docker("build", "-t", verifier, "-f", str(POSTGRES_DIR / files[0]),
               "--build-arg", f"POSTGRES_IMAGE={POSTGRES_IMAGE}", str(POSTGRES_DIR), timeout=300)
    return verifier


def resource_args(limits):
    memory = f"{limits['mem_mib']}m"
    return ["--cpus", str(limits["vcpu"]), "--memory", memory, "--memory-swap", memory]


def database_resources(container, limits):
    result = docker("exec", container, "sh", "-c",
                    'cat /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/memory.events; '
                    'printf "memory_peak_bytes "; cat /sys/fs/cgroup/memory.peak',
                    check=False)
    counters = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        if value.isdecimal():
            counters[key] = int(value)
    return {
        **limits,
        "cpu_usage_us": counters.get("usage_usec"),
        "memory_peak_bytes": counters.get("memory_peak_bytes"),
        "oom_kills": counters.get("oom_kill"),
    }


def cleanup(trial_id, network):
    errors = []
    try:
        containers = docker("ps", "-aq", "--filter", f"label={TRIAL_LABEL}={trial_id}").stdout.split()
        if containers:
            docker("rm", "--force", "--volumes", *containers)
    except (OSError, subprocess.SubprocessError):
        errors.append("cleanup: could not remove trial containers")
    try:
        networks = docker("network", "ls", "-q", "--filter",
                          f"label={TRIAL_LABEL}={trial_id}").stdout.split()
        if networks:
            docker("network", "rm", network)
    except (OSError, subprocess.SubprocessError):
        errors.append("cleanup: could not remove trial network")
    return errors


class LocalDockerBench:
    """Bench backend with the same run(spec) entry point as Jeff's Docker backend."""

    def run(self, spec):
        with _RUNNER_LOCK:
            return self._run(spec)

    def _run(self, spec):
        try:
            settings = validate(spec)
        except (ValueError, OverflowError) as error:
            return failure("artifact_error", str(error))

        try:
            verifier_image = prepare_images()
        except (OSError, subprocess.SubprocessError):
            return failure("infra_error", "images: could not prepare pinned Postgres and verifier images")

        # Pulls and builds are runner provisioning. Trial timing starts after images are ready.
        started = time.monotonic()
        deadline = started + spec["timeout_s"]
        trial_id = f"recursiveeval-{uuid.uuid4().hex[:12]}"
        network, database, verifier = (f"{trial_id}-{role}" for role in ("net", "db", "verifier"))
        label = f"{TRIAL_LABEL}={trial_id}"
        password = secrets.token_hex(24)
        password_env = dict(os.environ, POSTGRES_PASSWORD=password, PGPASSWORD=password)
        phase = "create network"
        result = failure("infra_error", "trial did not finish")

        def trial_docker(*args, **kwargs):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("trial", spec["timeout_s"])
            return docker(*args, timeout=remaining, **kwargs)

        try:
            trial_docker("network", "create", "--internal", "--label", label, network)
            phase = "start Postgres"
            arguments = [arg for setting, value in settings.items() for arg in ("-c", f"{setting}={value}")]
            trial_docker("run", "--detach", "--pull", "never", "--name", database, "--label", label,
                         "--network", network, "--network-alias", "postgres", "--shm-size", "256m",
                         *resource_args(spec["tier_spec"]), "--env", "POSTGRES_DB=bench",
                         "--env", "POSTGRES_PASSWORD", POSTGRES_IMAGE, "postgres", *arguments,
                         env=password_env)
            while trial_docker("exec", database, "pg_isready", "-h", "127.0.0.1",
                               "-U", "postgres", "-d", "bench", check=False).returncode:
                running = trial_docker("inspect", "--format", "{{.State.Running}}", database)
                if running.stdout.strip() != "true":
                    result = failure("artifact_error", "Postgres exited before it accepted connections")
                    break
                time.sleep(0.1)
            else:
                pg_start_s = time.monotonic() - started
                phase = "run verifier"
                worker_spec = {key: spec[key] for key in
                               ("scale", "clients", "jobs", "seed", "warmup_s", "scenarios")}
                output = trial_docker("run", "--pull", "never", "--name", verifier, "--label", label,
                                      "--network", network, *resource_args(spec["loadgen_spec"]),
                                      "--env", "PGHOST=postgres", "--env", "PGDATABASE=bench",
                                      "--env", "PGUSER=postgres", "--env", "PGPASSWORD",
                                      verifier_image, "--spec", json.dumps(worker_spec),
                                      env=password_env)
                worker_result = json.loads(output.stdout)
                if not isinstance(worker_result, dict) or not {"ok", "status", "phases", "scenarios",
                                                               "checks", "errors", "invariant"} <= worker_result.keys():
                    raise ValueError("verifier result is missing required fields")
                result = dict(worker_result, schema=SCHEMA)
                result["phases"]["pg_start_s"] = pg_start_s
                try:
                    result["resources"] = database_resources(database, spec["tier_spec"])
                except (OSError, subprocess.SubprocessError):
                    result["resources"] = dict(spec["tier_spec"])
        except subprocess.TimeoutExpired:
            result = failure("timeout", f"{phase}: trial deadline exceeded")
        except (OSError, subprocess.CalledProcessError, ValueError) as error:
            result = failure("infra_error", f"{phase}: {type(error).__name__}")
        finally:
            cleanup_errors = cleanup(trial_id, network)
            if cleanup_errors:
                result.update(ok=False, status="infra_error")
                result["errors"] = (result["errors"] + cleanup_errors)[:5]
            result["machine_seconds"] = min(time.monotonic() - started, spec["timeout_s"])
            result["trial_id"] = trial_id
            result["task_id"] = spec.get("task_id")
            result["loadgen_limits"] = dict(spec["loadgen_spec"])
            result["images"] = {"postgres": POSTGRES_IMAGE, "verifier": verifier_image}
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True, type=Path, help="path to the resolved trial JSON")
    parser.add_argument("--output", type=Path, help="optional path for the same JSON printed to stdout")
    args = parser.parse_args()
    try:
        spec = json.loads(args.spec.read_text())
    except (OSError, ValueError) as error:
        result = failure("artifact_error", f"cannot load spec: {error}")
    else:
        result = LocalDockerBench().run(spec)
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report)
    print(report, end="")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
