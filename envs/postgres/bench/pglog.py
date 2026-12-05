"""Parse pgbench per-transaction logs (-l). Stdlib only: also runs inside the bench container.

Line format (PostgreSQL 17 docs, "Per-Transaction Logging"):
    client_id transaction_no time script_no time_epoch time_us [schedule_lag] [retries]
- time: elapsed microseconds, or 'skipped' (--rate with --latency-limit), or 'failed'
  ('serialization' / 'deadlock' with --failures-detailed).
- schedule_lag: present only with --rate. retries: present only if --max-tries != 1.
Under --rate, latency is measured from the scheduled start, so `time` already includes
schedule lag (docs example: time 6173 us, lag 4304 us, counted late at a 5 ms limit).
"""
from __future__ import annotations

import glob
import math

FAIL_TOKENS = {"failed", "serialization", "deadlock"}


def parse_line(line: str) -> dict | None:
    parts = line.split()
    if len(parts) < 6:
        return None
    t = parts[2]
    if t == "skipped":
        status, latency_us = "skipped", None
    elif t in FAIL_TOKENS:
        status, latency_us = "failed", None
    else:
        status, latency_us = "completed", int(t)
    return {
        "status": status,
        "latency_us": latency_us,
        "script_no": int(parts[3]),
        "t_end": int(parts[4]) + int(parts[5]) / 1e6,
        "schedule_lag_us": int(parts[6]) if len(parts) > 6 else None,
    }


def parse_files(prefix: str) -> list[dict]:
    """All worker logs for one pgbench process: <prefix>.<pid> and <prefix>.<pid>.<n>."""
    out = []
    for path in sorted(glob.glob(prefix + ".*")):
        with open(path) as f:
            for line in f:
                e = parse_line(line)
                if e:
                    out.append(e)
    return out


def _pctl(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    k = max(0, math.ceil(p / 100 * len(sorted_vals)) - 1)  # nearest rank
    return sorted_vals[k]


def scenario_stats(entries: list[dict], duration_s: float, latency_cap_ms: float,
                   percentile: float = 99, compliance_target: float = 0.99) -> dict:
    lat_ms = sorted(e["latency_us"] / 1000 for e in entries if e["status"] == "completed")
    n_completed = len(lat_ms)
    n_skipped = sum(e["status"] == "skipped" for e in entries)
    n_failed = sum(e["status"] == "failed" for e in entries)
    n_late = sum(l > latency_cap_ms for l in lat_ms)
    n_good = n_completed - n_late
    n_sched = n_completed + n_skipped + n_failed
    pctl = _pctl(lat_ms, percentile)
    compliance = n_good / n_sched if n_sched else 0.0
    return {
        "n_scheduled": n_sched, "n_completed": n_completed, "n_good": n_good,
        "n_late": n_late, "n_skipped": n_skipped, "n_failed": n_failed,
        "p50_ms": _pctl(lat_ms, 50), "p95_ms": _pctl(lat_ms, 95), "p99_ms": _pctl(lat_ms, 99),
        f"p{percentile:g}_ms": pctl,
        "good_tps": n_good / duration_s if duration_s else 0.0,
        "slo_compliance": compliance,
        "error_rate": n_failed / n_sched if n_sched else 0.0,
        "slo_met": compliance >= compliance_target and pctl is not None and pctl <= latency_cap_ms,
        "duration_s": duration_s,
        "latency_cap_ms": latency_cap_ms,
    }
