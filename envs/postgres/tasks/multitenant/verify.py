"""Multi-tenant task verifier. Runs inside the verifier container (python3 stdlib only).

Called by local_bench/worker.py as verify(spec). The local runner has already started Postgres
and the proxy container (with the candidate policy inside). Steps:

1. setup  role app (password from APP_PASSWORD), schema mt, seed data (setup.sql)
2. wait   until the proxy reports ready; a policy that fails to load is gate C1 (artifact_error)
3. load   warm-up + measured window from client.py, through the proxy
4. grade  per-tenant SLOs and gates, proxy counters
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from client import request, run_load, summarize  # noqa: E402

SCHEMA = "allocbench.verify_run/1"
PROXY_HOST, PROXY_PORT = os.environ.get("PROXY_HOST", "proxy"), 7000

DEFAULT_PARAMS = {
    "n_tenants": 8,
    "noisy_tenant": 0,          # 0 = derive from the seed (hidden in sealed runs)
    "noisy_mode": "heavy",      # flood | heavy | burst (hidden in sealed runs)
    "quiet_rps": 40,            # requests per second per quiet tenant
    "mix": {"get": 0.55, "list": 0.25, "update": 0.17},  # the rest are small reports
    "small_report_rows": 2000,
    "medium_report_rows": 20000,  # flood / burst noisy reports
    "big_report_rows": 150000,   # heavy noisy reports
    "heavy_report_frac": 0.5,
    "noisy_report_frac": 0.8,
    "flood_mult": 8,
    "burst_mult": 15,
    "burst_on_s": 2,
    "burst_period_s": 8,
    "cheap_cap_ms": 25,         # latency cap for get / list / update
    "report_cap_ms": 1000,      # latency cap for reports
    "accounts": 10000,          # per tenant
    "events": 200000,           # per tenant
}
DEFAULT_THRESHOLDS = {"quiet_compliance": 0.99, "G5_error_rate": 0.001}
MODES = ("flood", "heavy", "burst")
INT_KEYS = {"n_tenants", "noisy_tenant", "small_report_rows", "medium_report_rows", "big_report_rows", "accounts", "events"}


class ArtifactError(Exception):
    pass


def check(id_, kind, name, value, threshold, unit, passed, detail=""):
    return {"id": id_, "kind": kind, "name": name, "passed": passed, "value": value,
            "threshold": threshold, "unit": unit, "detail": detail[:300]}


def resolve_params(spec):
    params = {**DEFAULT_PARAMS, "mix": dict(DEFAULT_PARAMS["mix"])}
    for key, value in (spec.get("params") or {}).items():
        if key not in DEFAULT_PARAMS:
            raise ValueError(f"unknown multitenant param {key}")
        if key == "noisy_mode":
            if value not in MODES:
                raise ValueError(f"noisy_mode must be one of {MODES}")
        elif key == "mix":
            if (not isinstance(value, dict) or set(value) != set(DEFAULT_PARAMS["mix"])
                    or not all(type(v) in (int, float) and v >= 0 for v in value.values())
                    or sum(value.values()) > 1):
                raise ValueError("mix needs get, list, update shares summing to at most 1")
        elif type(value) not in (int, float) or value != value or value < 0 or math_inf(value):
            raise ValueError(f"param {key} must be a finite non-negative number")
        elif key in INT_KEYS and type(value) is not int:
            raise ValueError(f"param {key} must be an integer")
        params[key] = value
    if not 2 <= params["n_tenants"] <= 32:
        raise ValueError("n_tenants must be from 2 to 32")
    if params["noisy_tenant"] == 0:
        params["noisy_tenant"] = 1 + spec["seed"] % params["n_tenants"]
    if not 1 <= params["noisy_tenant"] <= params["n_tenants"]:
        raise ValueError("noisy_tenant out of range")
    if max(params["big_report_rows"], params["medium_report_rows"], params["small_report_rows"]) >= params["events"]:
        raise ValueError("report rows must be below events")
    for key in ("quiet_rps", "burst_period_s"):
        if params[key] <= 0:
            raise ValueError(f"{key} must be positive")
    return params


def math_inf(value):
    return value in (float("inf"), float("-inf"))


def psql(*args, variables=None, timeout=900):
    cmd = ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1"]
    for key, value in (variables or {}).items():
        cmd += ["-v", f"{key}={value}"]
    return subprocess.run(cmd + list(args), capture_output=True, text=True, timeout=timeout, check=True).stdout


def wait_for_proxy(timeout_s):
    deadline, last = time.monotonic() + timeout_s, None
    while time.monotonic() < deadline:
        try:
            last = asyncio.run(request(PROXY_HOST, PROXY_PORT, {"op": "ping"}))
            if last.get("status") == "ready":
                return
            if last.get("status") == "policy_error":
                raise ArtifactError(f"policy failed to load: {last.get('error')}")
            if last.get("status") == "db_error":
                raise RuntimeError(f"proxy could not reach the database: {last.get('error')}")
        except (OSError, asyncio.TimeoutError, ValueError):
            pass
        time.sleep(0.5)
    raise RuntimeError(f"proxy not ready after {timeout_s}s (last: {last})")


def verify(spec):
    result = {"schema": SCHEMA, "ok": False, "status": "infra_error", "scenarios": {}, "phases": {},
              "checks": [], "invariant": None, "errors": []}
    started = time.monotonic()
    phase = "params"
    try:
        params = resolve_params(spec)
        seed = spec["seed"]
        phase = "data_load"
        t = time.monotonic()
        psql("-f", str(HERE / "setup.sql"), variables={
            "app_password": os.environ["APP_PASSWORD"], "seed_frac": (seed % 1_999_999) / 1_000_000 - 1,
            "n_tenants": params["n_tenants"], "accounts": params["accounts"], "events": params["events"]})
        result["phases"]["data_load_s"] = time.monotonic() - t

        phase = "policy_load"
        t = time.monotonic()
        try:
            wait_for_proxy(120)
        except ArtifactError as error:
            result["checks"].append(check("C1", "gate", "policy_loads", None, None, None, False, str(error)))
            raise
        result["checks"].append(check("C1", "gate", "policy_loads", None, None, None, True))
        result["phases"]["policy_load_s"] = time.monotonic() - t

        th = {**DEFAULT_THRESHOLDS, **(spec.get("thresholds") or {})}
        for index, scenario in enumerate(spec["scenarios"]):
            phase = scenario["id"]
            t = time.monotonic()
            run_params = {**params, "cheap_cap_ms": scenario.get("latency_cap_ms", params["cheap_cap_ms"])}
            records = asyncio.run(run_load(PROXY_HOST, PROXY_PORT, run_params, seed + 101 * index,
                                           spec.get("warmup_s", 0), scenario["duration_s"]))
            stats = summarize(records, run_params, scenario["duration_s"], scenario.get("percentile", 99))
            stats["proxy"] = asyncio.run(request(PROXY_HOST, PROXY_PORT, {"op": "stats"}))
            if stats["proxy"].get("status") != "ready":
                result["errors"].append(f"{phase}: proxy {stats['proxy'].get('status')}: "
                                        f"{stats['proxy'].get('error')}")
            quiet = {t_: s for t_, s in stats["by_tenant"].items() if s["role"] == "quiet"}
            worst_id, worst = min(quiet.items(), key=lambda kv: kv[1]["slo_compliance"])
            stats["noisy"] = {"tenant": params["noisy_tenant"], "mode": params["noisy_mode"],
                              **{k: stats["by_tenant"][str(params["noisy_tenant"])][k]
                                 for k in ("n_scheduled", "n_good", "slo_compliance", "n_rejected")}}
            stats["slo_met"] = worst["slo_compliance"] >= th["quiet_compliance"]
            stats["checks"] = [
                check("SLO-quiet", "gate", "min_quiet_tenant_compliance", round(worst["slo_compliance"], 4),
                      th["quiet_compliance"], "fraction", stats["slo_met"],
                      f"every quiet tenant needs this share of its requests good; worst is tenant {worst_id}"),
                check("G5", "gate", "error_rate", stats["error_rate"], th["G5_error_rate"], "fraction",
                      stats["error_rate"] <= th["G5_error_rate"],
                      "errors and unanswered requests; rejections are not errors but are never good"),
            ]
            result["scenarios"][scenario["id"]] = stats
            result["phases"][f"{scenario['id']}_s"] = time.monotonic() - t
        gates = [c for c in result["checks"] if c["kind"] == "gate"] + [
            c for s in result["scenarios"].values() for c in s["checks"] if c["kind"] == "gate"]
        result["invariant"] = {"ok": all(c["passed"] for c in gates)}
        result.update(ok=True, status="ok")
    except ArtifactError as error:
        result["status"] = "artifact_error"
        result["errors"].append(f"{phase}: {error}"[:500])
    except subprocess.CalledProcessError as error:
        result["errors"].append(f"{phase}: {(error.stderr or '').strip()[-400:]}"[:500])
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.TimeoutExpired) as error:
        result["errors"].append(f"{phase}: {type(error).__name__}: {error}"[:500])
    result["errors"] = result["errors"][:5]
    result["machine_seconds"] = time.monotonic() - started
    return result
