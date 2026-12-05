"""Local Docker backend for the resolved Postgres verification spec."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import time
import uuid

from envs.postgres import knobs


POSTGRES_IMAGE = "postgres:17-bookworm@sha256:1eff563f6c868b9b433566e9f3cf6e5c79fbd3b95bf70ec7277d376cdbfc50d7"
POSTGRES_DIR = Path(__file__).resolve().parent
SCHEMA = "allocbench.verify_run/1"
TRIAL_LABEL = "io.recursiveeval.trial"
_RUNNER_LOCK = threading.Lock()


DESIGN_WORKLOADS = {"fanout"}           # tasks whose candidate includes a SQL bundle
POLICY_WORKLOADS = {"multitenant"}      # tasks whose candidate is a Python scheduling policy
MAX_BUNDLE_BYTES = 120_000
MAX_POLICY_BYTES = 200_000
PROXY_SPEC = {"vcpu": 2, "mem_mib": 1024}  # fixed by the harness; not part of the priced tier
PROXY_POOL_SIZE = 32
SCENARIO_KEYS = {"id", "rate_tps", "duration_s", "latency_cap_ms", "percentile"}
DESIGN_SCENARIO_KEYS = SCENARIO_KEYS | {"freshness_s"}


def docker(*args, timeout=10, env=None, check=True, input=None):
    return subprocess.run(["docker", *args], timeout=timeout, env=env, check=check,
                          capture_output=True, text=True, input=input)


def integer(value, name, *, minimum=1, maximum=2**63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    return value


def validate(spec):
    if not isinstance(spec, dict):
        raise ValueError("spec must be a JSON object")
    workload = spec.get("workload")
    if workload != "W1" and workload not in DESIGN_WORKLOADS | POLICY_WORKLOADS:
        raise ValueError(f"the local backend supports W1 and {sorted(DESIGN_WORKLOADS | POLICY_WORKLOADS)}")
    if spec.get("faults"):
        raise ValueError("fault schedules are unavailable in the local backend")
    design = workload in DESIGN_WORKLOADS
    if design != bool(spec.get("bundle_path")):
        raise ValueError(f"{workload} requires bundle_path" if design else f"{workload} does not take a SQL bundle")
    policy = workload in POLICY_WORKLOADS
    if policy != bool(spec.get("policy_path")):
        raise ValueError(f"{workload} requires policy_path" if policy else f"{workload} does not take a policy")
    if design or policy:
        for name in ("params", "thresholds"):
            if not isinstance(spec.get(name, {}), dict):
                raise ValueError(f"{name} must be a JSON object")
        integer(spec.get("settle_s", 5), "settle_s", minimum=0, maximum=600)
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
        if set(scenario) - (DESIGN_SCENARIO_KEYS if design or policy else SCENARIO_KEYS):
            raise ValueError(f"{scenario_id}: only steady-load scenarios are supported")
        if "freshness_s" in scenario:
            integer(scenario["freshness_s"], f"{scenario_id}.freshness_s", maximum=600)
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


def read_bundle(spec):
    """The candidate SQL for a design task, read on the trusted side and sent over stdin."""
    if not spec.get("bundle_path"):
        return None
    data = Path(spec["bundle_path"]).read_bytes()
    if len(data) > MAX_BUNDLE_BYTES:
        raise ValueError(f"bundle is larger than {MAX_BUNDLE_BYTES} bytes")
    text = data.decode("utf-8")
    if "\x00" in text:
        raise ValueError("bundle contains a NUL byte")
    return text


def read_policy(spec):
    """The candidate scheduling policy for a policy task (Python source)."""
    if not spec.get("policy_path"):
        return None
    data = Path(spec["policy_path"]).read_bytes()
    if len(data) > MAX_POLICY_BYTES:
        raise ValueError(f"policy is larger than {MAX_POLICY_BYTES} bytes")
    return data.decode("utf-8")


def prepare_proxy_image():
    files = ["local_bench/Dockerfile.proxy", "tasks/multitenant/proxy.py", "tasks/multitenant/policy_host.py"]
    fingerprint = hashlib.sha256()
    for file in files:
        fingerprint.update(file.encode())
        fingerprint.update((POSTGRES_DIR / file).read_bytes())
    image = f"recursiveeval-proxy:{fingerprint.hexdigest()[:16]}"
    if docker("image", "inspect", image, check=False).returncode:
        docker("build", "-t", image, "-f", str(POSTGRES_DIR / files[0]), str(POSTGRES_DIR), timeout=600)
    return image


def failure(status, error):
    return {"schema": SCHEMA, "ok": False, "status": status, "machine_seconds": 0.0,
            "scenarios": {}, "phases": {}, "checks": [], "invariant": None,
            "errors": [error[:500]]}


def prepare_images():
    files = ["local_bench/Dockerfile", "local_bench/worker.py", "bench/pglog.py"]
    files += sorted(str(path.relative_to(POSTGRES_DIR)) for path in (POSTGRES_DIR / "tasks").rglob("*")
                    if path.is_file() and "__pycache__" not in path.parts)
    fingerprint = hashlib.sha256(POSTGRES_IMAGE.encode())
    for file in files:
        fingerprint.update(file.encode())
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


DIAGNOSTICS_SQL = """
SELECT json_build_object(
  'database', (SELECT json_build_object(
      'cache_hit_pct', round(100.0 * blks_hit / nullif(blks_hit + blks_read, 0), 2),
      'xact_commit', xact_commit, 'xact_rollback', xact_rollback, 'deadlocks', deadlocks,
      'temp_files', temp_files, 'temp_bytes', temp_bytes, 'conflicts', conflicts)
    FROM pg_stat_database WHERE datname = current_database()),
  'tables', (SELECT coalesce(json_agg(t ORDER BY t.bytes DESC), '[]'::json) FROM (
      SELECT schemaname || '.' || relname AS "table", seq_scan, seq_tup_read, idx_scan, n_tup_ins, n_tup_upd,
             n_tup_del, n_dead_tup, n_live_tup, pg_total_relation_size(relid) AS bytes
      FROM pg_stat_user_tables WHERE schemaname NOT IN ('harness', 'pg_toast')
      ORDER BY pg_total_relation_size(relid) DESC LIMIT 12) t),
  'checkpoints', (SELECT json_build_object('timed', num_timed, 'requested', num_requested)
                  FROM pg_stat_checkpointer),
  'wal_bytes', (SELECT wal_bytes FROM pg_stat_wal))
"""
LOG_LEVELS = ("ERROR:", "FATAL:", "PANIC:", "WARNING:")


def database_diagnostics(container):
    """[jeff] Server-side view of the trial (cumulative since start, includes data load): pg_stat counters and
    the Postgres log's error lines. Best effort: never fails a trial."""
    out = {}
    try:
        r = docker("exec", "--user", "postgres", container, "psql", "-X", "-At", "-d", "bench", "-c",
                   DIAGNOSTICS_SQL, timeout=30, check=False)
        if r.returncode == 0 and r.stdout.strip():
            out.update(json.loads(r.stdout.strip()))
        else:
            out["error"] = (r.stderr or "psql failed").strip()[-200:]
        logs = docker("logs", "--tail", "2000", container, timeout=30, check=False)
        lines = [l.strip() for l in (logs.stdout + logs.stderr).splitlines() if any(k in l for k in LOG_LEVELS)]
        counts = {}
        for l in lines:
            k = next(k for k in LOG_LEVELS if k in l)[:-1].lower()
            counts[k] = counts.get(k, 0) + 1
        samples = list(dict.fromkeys(l.split(" UTC ", 1)[-1][:240] for l in lines))[-8:]
        out["log"] = {"counts": counts, "samples": samples}
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        out["error"] = f"{type(error).__name__}: {error}"[:200]
    return out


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
        # One trial at a time on this machine, across processes too (parallel DGM runs share the CPUs): a flock on
        # a host-wide file, so concurrent runs never contaminate each other's latency measurements.
        lock_path = os.environ.get("RECURSIVEEVAL_TRIAL_LOCK", os.path.join(tempfile.gettempdir(),
                                                                            "recursiveeval-localdocker.lock"))
        with _RUNNER_LOCK, open(lock_path, "a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                return self._run(spec)
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _run(self, spec):
        try:
            settings = validate(spec)
            bundle = read_bundle(spec)
            policy = read_policy(spec)
        except (ValueError, OverflowError, OSError, UnicodeDecodeError) as error:
            return failure("artifact_error", str(error))

        try:
            verifier_image = prepare_images()
            proxy_image = prepare_proxy_image() if policy is not None else None
        except (OSError, subprocess.SubprocessError):
            return failure("infra_error", "images: could not prepare pinned Postgres, verifier and proxy images")

        # Pulls and builds are runner provisioning. Trial timing starts after images are ready.
        started = time.monotonic()
        deadline = started + spec["timeout_s"]
        trial_id = f"recursiveeval-{uuid.uuid4().hex[:12]}"
        network, database, verifier = (f"{trial_id}-{role}" for role in ("net", "db", "verifier"))
        label = f"{TRIAL_LABEL}={trial_id}"
        password = secrets.token_hex(24)
        app_password = secrets.token_hex(24)  # the proxy's database role (policy tasks only)
        password_env = dict(os.environ, POSTGRES_PASSWORD=password, PGPASSWORD=password,
                            APP_PASSWORD=app_password)
        proxy = f"{trial_id}-proxy"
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
                if policy is not None:
                    phase = "start proxy"
                    n_tenants = (spec.get("params") or {}).get("n_tenants", 8)
                    trial_docker("create", "--name", proxy, "--label", label, "--network", network,
                                 "--network-alias", "proxy", *resource_args(PROXY_SPEC),
                                 "--env", "PGHOST=postgres", "--env", "PGDATABASE=bench",
                                 "--env", "PGUSER=app", "--env", "PGPASSWORD=" + app_password,
                                 "--env", f"POOL_SIZE={PROXY_POOL_SIZE}", "--env", f"N_TENANTS={int(n_tenants)}",
                                 proxy_image)
                    with tempfile.TemporaryDirectory() as tmp:
                        policy_file = Path(tmp) / "policy.py"
                        policy_file.write_text(policy)
                        trial_docker("cp", str(policy_file), f"{proxy}:/policy/policy.py")
                    trial_docker("start", proxy)
                phase = "run verifier"
                keys = ["scale", "clients", "jobs", "seed", "warmup_s", "scenarios", "workload"]
                if bundle is not None or policy is not None:
                    keys += ["params", "thresholds", "settle_s"]
                worker_spec = {key: spec[key] for key in keys if key in spec}
                output = trial_docker("run", "--interactive", "--pull", "never", "--name", verifier,
                                      "--label", label, "--network", network,
                                      *resource_args(spec["loadgen_spec"]),
                                      "--env", "PGHOST=postgres", "--env", "PGDATABASE=bench",
                                      "--env", "PGUSER=postgres", "--env", "PGPASSWORD",
                                      "--env", "APP_PASSWORD", "--env", "PROXY_HOST=proxy",
                                      verifier_image, "--spec", json.dumps(worker_spec),
                                      env=password_env, input=bundle or "")
                worker_result = json.loads(output.stdout)
                if not isinstance(worker_result, dict) or not {"ok", "status", "phases", "scenarios",
                                                               "checks", "errors", "invariant"} <= worker_result.keys():
                    raise ValueError("verifier result is missing required fields")
                result = dict(worker_result, schema=SCHEMA)
                result["phases"]["pg_start_s"] = pg_start_s
                if policy is not None:
                    # The candidate's own stderr (tracebacks, prints) helps it debug; nothing secret is in it.
                    logs = trial_docker("logs", "--tail", "40", proxy, check=False)
                    result["policy_log"] = (logs.stdout + logs.stderr)[-2000:]
                try:
                    result["resources"] = database_resources(database, spec["tier_spec"])
                    result["diagnostics"] = database_diagnostics(database)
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
        for key in ("bundle_path", "policy_path"):
            if isinstance(spec, dict) and isinstance(spec.get(key), str):
                # A relative path in a spec file is relative to that file.
                spec[key] = str((args.spec.parent / spec[key]).resolve())
        result = LocalDockerBench().run(spec)
    report = json.dumps(result, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.write_text(report)
    print(report, end="")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
