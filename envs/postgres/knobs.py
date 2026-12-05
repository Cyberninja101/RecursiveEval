"""Knob allowlist (README 'Action space v0') and gate G3: allowlist only, in range.

Value formats accepted from loops:
- memory: "512MB", "1GB", "64kB" (Postgres units, case-sensitive), or a bare number = MB.
- time:   "30s", "5min", "200ms", "1h", or a bare number in the knob's base unit.
- int/float/enum: as given.
Normalized output is what gets passed to `postgres -c name=value`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable

MEM_UNITS_KB = {"kB": 1, "MB": 1024, "GB": 1024**2, "TB": 1024**3}
TIME_UNITS_MS = {"us": 0.001, "ms": 1, "s": 1000, "min": 60_000, "h": 3_600_000, "d": 86_400_000}

FIXED = {"fsync": "on", "synchronous_commit": "on", "full_page_writes": "on",
         "autovacuum": "on", "wal_level": "replica"}

Bound = float | Callable[[float], float]  # constant, or f(tier_ram_kb)


@dataclass(frozen=True)
class Knob:
    kind: str                 # mem | time | int | float | enum
    lo: Bound = None
    hi: Bound = None
    restart: bool = False
    base_unit: str = ""       # for time knobs: unit of a bare number
    choices: tuple = ()
    specials: tuple = ()      # allowed out-of-range sentinel values (e.g. wal_buffers -1)


def _mb(x):
    return x * 1024


KNOBS: dict[str, Knob] = {
    "shared_buffers": Knob("mem", _mb(32), lambda ram: 0.60 * ram, restart=True),
    "effective_cache_size": Knob("mem", lambda ram: 0.25 * ram, lambda ram: 0.90 * ram),
    "work_mem": Knob("mem", _mb(1), _mb(256)),
    "maintenance_work_mem": Knob("mem", _mb(16), lambda ram: 0.25 * ram),
    "max_connections": Knob("int", 20, 500, restart=True),
    "wal_buffers": Knob("mem", _mb(1), _mb(64), restart=True, specials=(-1,)),
    "max_wal_size": Knob("mem", _mb(256), _mb(8 * 1024)),
    "min_wal_size": Knob("mem", _mb(64), _mb(2 * 1024)),
    "checkpoint_timeout": Knob("time", 30_000, 1_800_000, base_unit="s"),
    "checkpoint_completion_target": Knob("float", 0.5, 0.95),
    "wal_compression": Knob("enum", choices=("off", "pglz", "lz4", "zstd")),
    "commit_delay": Knob("int", 0, 1000),
    "commit_siblings": Knob("int", 1, 20),
    "bgwriter_delay": Knob("time", 10, 1000, base_unit="ms"),
    "bgwriter_lru_maxpages": Knob("int", 0, 1000),
    "bgwriter_lru_multiplier": Knob("float", 0.0, 10.0),
    "random_page_cost": Knob("float", 1.0, 4.0),
    "effective_io_concurrency": Knob("int", 0, 256),
    "max_worker_processes": Knob("int", 2, 16, restart=True),
    "max_parallel_workers": Knob("int", 0, 16),
    "max_parallel_workers_per_gather": Knob("int", 0, 8),
    "default_statistics_target": Knob("int", 10, 1000),
    "jit": Knob("enum", choices=("on", "off")),
    "autovacuum_naptime": Knob("time", 1_000, 600_000, base_unit="s"),
    "autovacuum_vacuum_cost_limit": Knob("int", 1, 10000, specials=(-1,)),
    "autovacuum_vacuum_scale_factor": Knob("float", 0.0, 0.5),
}


def _bound(b: Bound, ram_kb: float) -> float:
    return b(ram_kb) if callable(b) else b


def _parse_mem_kb(v: Any) -> float:
    if isinstance(v, bool):
        raise ValueError("bool is not a memory value")
    if isinstance(v, (int, float)):
        return float(v) * 1024  # bare number = MB
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*(kB|MB|GB|TB)?\s*", str(v))
    if not m:
        raise ValueError(f"bad memory value {v!r} (use e.g. '512MB')")
    return float(m.group(1)) * MEM_UNITS_KB[m.group(2) or "MB"]


def _parse_time_ms(v: Any, base_unit: str) -> float:
    if isinstance(v, bool):
        raise ValueError("bool is not a time value")
    if isinstance(v, (int, float)):
        return float(v) * TIME_UNITS_MS[base_unit]
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(us|ms|s|min|h|d)?\s*", str(v))
    if not m:
        raise ValueError(f"bad time value {v!r} (use e.g. '5min')")
    return float(m.group(1)) * TIME_UNITS_MS[m.group(2) or base_unit]


def check_and_normalize(config: dict, tier_mem_mib: float) -> tuple[dict[str, str], list[str]]:
    """Gate G3. Returns (normalized config, violations). Any violation => config is invalid."""
    if not isinstance(config, dict):
        return {}, ["config must be a JSON object of knob -> value"]
    ram_kb = tier_mem_mib * 1024
    out, bad = {}, []
    for name, raw in config.items():
        if name in FIXED:
            bad.append(f"G3: {name} is fixed ({FIXED[name]}) and cannot be set")
            continue
        k = KNOBS.get(name)
        if k is None:
            bad.append(f"G3: {name} is not in the knob allowlist")
            continue
        try:
            if k.kind == "enum":
                val = str(raw).lower()
                if val not in k.choices:
                    raise ValueError(f"must be one of {k.choices}")
                out[name] = val
                continue
            if k.kind == "mem":
                x = _parse_mem_kb(raw)
                if x / 1024 in k.specials or x in k.specials:
                    out[name] = str(int(x / 1024)) if x / 1024 in k.specials else str(int(x))
                    continue
                norm = f"{int(round(x))}kB"
            elif k.kind == "time":
                x = _parse_time_ms(raw, k.base_unit)
                norm = f"{int(round(x))}ms"
            elif k.kind == "int":
                if isinstance(raw, bool) or float(raw) != int(float(raw)):
                    raise ValueError("must be an integer")
                x = int(float(raw))
                if x in k.specials:
                    out[name] = str(x)
                    continue
                norm = str(x)
            else:  # float
                if isinstance(raw, bool):
                    raise ValueError("must be a number")
                x = float(raw)
                norm = repr(x)
            lo, hi = _bound(k.lo, ram_kb), _bound(k.hi, ram_kb)
            if not (lo - 1e-9 <= x <= hi + 1e-9):
                raise ValueError(f"out of range [{lo:g}, {hi:g}] (base units: kB / ms / count)")
            out[name] = norm
        except (ValueError, TypeError) as e:
            bad.append(f"G3: {name}={raw!r}: {e}")
    return out, bad


def allowlist_view(tier_mem_mib: dict[str, float]) -> dict:
    """Human/LLM-readable allowlist with per-tier memory ranges, for the task card shown to loops."""
    view = {}
    for name, k in KNOBS.items():
        d = {"kind": k.kind, "restart_required": k.restart}
        if k.kind == "enum":
            d["choices"] = list(k.choices)
        else:
            unit = {"mem": "MB", "time": "ms"}.get(k.kind, "")
            scale = 1024 if k.kind == "mem" else 1
            d["range_by_tier"] = {
                t: [round(_bound(k.lo, m * 1024) / scale, 3), round(_bound(k.hi, m * 1024) / scale, 3), unit]
                for t, m in tier_mem_mib.items()
            }
            if k.specials:
                d["also_allowed"] = list(k.specials)
        view[name] = d
    return {"knobs": view, "fixed": FIXED}
