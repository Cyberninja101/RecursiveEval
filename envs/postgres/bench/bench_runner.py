#!/usr/bin/env python3
"""Runs INSIDE the bench container, as the postgres user. Stdlib only.

Input:  --spec '<json>'  (built by envs.postgres.family.bench_spec)
Output: exactly one JSON line on stdout (also on failure).

v0 topology: Postgres and pgbench share one container. Container limits = tier + loadgen,
so the tier cap (G4) is approximate until the noise spike picks the final topology.
UNTESTED against a real container in this repo so far.
"""
import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from pglog import parse_files, scenario_stats  # noqa: E402

PGDATA = os.environ.get("PGDATA_BENCH", "/pgdata")
DB = "bench"
INVARIANT_SQL = (
    "select (select sum(abalance) from pgbench_accounts),"
    " (select sum(tbalance) from pgbench_tellers),"
    " (select sum(bbalance) from pgbench_branches),"
    " (select coalesce(sum(delta),0) from pgbench_history)"
)


def run(cmd, timeout, check=True):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=check)


def start_pg(config: dict, timeout: float):
    opts = " ".join(f"-c {k}={shlex.quote(str(v))}" for k, v in config.items())
    run(["pg_ctl", "-D", PGDATA, "-o", opts, "-w", "-t", str(int(timeout)), "-l", "/tmp/pg.log", "start"],
        timeout=timeout + 10)


def workload_args(workload: str) -> list[str]:
    if workload == "W1":
        return ["-b", "tpcb-like"]
    if workload == "W2":
        return ["-b", "tpcb-like@1", "-f", os.path.join(HERE, "w2_read.sql") + "@9"]
    raise NotImplementedError(f"workload {workload} not implemented in v0 runner")


def pgbench_cmd(spec, rate, duration, seed, log_prefix=None, latency_cap_ms=None):
    # --random-seed first, per the pgbench docs.
    cmd = ["pgbench", f"--random-seed={seed}", "-n", "-M", "prepared",
           "-c", str(spec["clients"]), "-j", str(spec["jobs"]), "-s", str(spec["scale"]),
           "-T", str(int(duration)), "-R", str(rate)]
    if latency_cap_ms is not None:
        cmd += ["-L", str(latency_cap_ms)]
    if log_prefix:
        cmd += ["-l", "--log-prefix", log_prefix]
    return cmd + workload_args(spec["workload"]) + [DB]


def run_scenario(spec, sc, seed, tmp):
    """Returns (stats, stderr_tail). Warm-up is a separate unlogged pgbench run."""
    rate, dur, cap = sc["rate_tps"], sc["duration_s"], sc["latency_cap_ms"]
    if spec.get("warmup_s"):
        run(pgbench_cmd(spec, rate, spec["warmup_s"], seed + 7919), timeout=spec["warmup_s"] + 60, check=False)
    sid = sc["id"]
    if sid == "S1":
        prefix = os.path.join(tmp, f"{sid}_base")
        p = run(pgbench_cmd(spec, rate, dur, seed, prefix, cap), timeout=dur + 60, check=False)
        entries, errs = parse_files(prefix), [p.stderr[-2000:]] if p.returncode else []
    elif sid == "S2":
        # r0 -> spike_multiplier x r0 for spike_fraction of the window (second pgbench) -> r0
        base_prefix, spike_prefix = os.path.join(tmp, f"{sid}_base"), os.path.join(tmp, f"{sid}_spike")
        base = subprocess.Popen(pgbench_cmd(spec, rate, dur, seed, base_prefix, cap),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        spike_start = 0.4 * dur
        spike_dur = max(1, int(sc["spike_fraction"] * dur))
        time.sleep(spike_start)
        spike = run(pgbench_cmd(spec, rate * (sc["spike_multiplier"] - 1), spike_dur, seed + 1,
                                spike_prefix, cap), timeout=spike_dur + 60, check=False)
        _, base_err = base.communicate(timeout=dur + 60)
        entries = parse_files(base_prefix) + parse_files(spike_prefix)
        errs = [e[-2000:] for e, rc in ((base_err, base.returncode), (spike.stderr, spike.returncode)) if rc]
    else:
        raise NotImplementedError(f"scenario {sid} not implemented in v0 runner")
    stats = scenario_stats(entries, dur, cap, sc.get("percentile", 99))
    stats["by_script"] = {
        str(s): scenario_stats([e for e in entries if e["script_no"] == s], dur, cap, sc.get("percentile", 99))
        for s in sorted({e["script_no"] for e in entries})
    }
    return stats, errs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec", required=True)
    spec = json.loads(ap.parse_args().spec)
    t0 = time.monotonic()
    out = {"ok": False, "scenarios": {}, "phases": {}, "errors": [], "invariant": None}
    try:
        t = time.monotonic()
        start_pg(spec["config"], timeout=120)
        out["phases"]["pg_start_s"] = time.monotonic() - t
        with tempfile.TemporaryDirectory() as tmp:
            for i, sc in enumerate(spec["scenarios"]):
                t = time.monotonic()
                stats, errs = run_scenario(spec, sc, spec["seed"] + 101 * i, tmp)
                out["scenarios"][sc["id"]] = stats
                out["errors"] += errs
                out["phases"][f"{sc['id']}_s"] = time.monotonic() - t
        if spec.get("check_invariants"):
            r = run(["psql", "-At", "-F", " ", "-d", DB, "-c", INVARIANT_SQL], timeout=120)
            vals = [int(float(x)) for x in r.stdout.split()]
            out["invariant"] = {"sums": vals, "ok": len(set(vals)) == 1}
        out["ok"] = True
    except Exception as e:  # report, never crash silently: the harness charges measured seconds
        out["errors"].append(f"{type(e).__name__}: {e}")
    finally:
        try:
            run(["pg_ctl", "-D", PGDATA, "-m", "fast", "-w", "stop"], timeout=60, check=False)
        except Exception:
            pass
        out["machine_seconds"] = time.monotonic() - t0
        print(json.dumps(out), flush=True)


if __name__ == "__main__":
    main()
