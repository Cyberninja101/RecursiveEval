"""Postgres task family: task cards, tiers, gates, bench specs, SLO efficiency E."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import yaml

from envs.postgres import knobs
from harness import REPO_ROOT

TASK_DIR = REPO_ROOT / "tasks" / "postgres"
BENCH_DIR = Path(__file__).resolve().parent / "bench"

# README 'Environment': tiers enforced by the container runtime (G4).
TIER_SPECS = {
    "S": {"vcpu": 1, "mem_mib": 1024},
    "M": {"vcpu": 2, "mem_mib": 2048},
    "L": {"vcpu": 4, "mem_mib": 4096},
}
LOADGEN_SPEC = {"vcpu": 1, "mem_mib": 1024}  # placeholder sizing for the pgbench side

START_OVERHEAD_S = 30      # worst-case pg start + container overhead, for budget holds
PER_SCENARIO_SLACK_S = 15
INVARIANT_CHECK_S = 15


def load_task(task_id: str) -> dict:
    return yaml.safe_load((TASK_DIR / f"{task_id}.yaml").read_text())


def list_tasks() -> list[str]:
    return sorted(p.stem for p in TASK_DIR.glob("*.yaml"))


def public_task_view(task: dict) -> dict:
    """Task card as shown to loops: no hidden-eval seeds or reference values."""
    t = copy.deepcopy(task)
    t.pop("reference", None)
    t.pop("noise_band_q", None)
    he = t.get("hidden_eval", {})
    he.pop("seed_salt", None)
    t["tier_specs"] = {k: TIER_SPECS[k] for k in task["tiers"]}
    t["action_space"] = knobs.allowlist_view({k: TIER_SPECS[k]["mem_mib"] for k in task["tiers"]})
    return t


def config_hash(config: dict, tier: str) -> str:
    return hashlib.sha256(json.dumps([tier, config], sort_keys=True).encode()).hexdigest()[:12]


def check_gates(config: dict, tier: str, task: dict) -> tuple[dict, list[str]]:
    """G3 (allowlist/range) + G4 (tier from menu). Returns (normalized config, violations)."""
    if tier not in task["tiers"]:
        return {}, [f"G4: tier {tier!r} not in task menu {task['tiers']}"]
    return knobs.check_and_normalize(config, TIER_SPECS[tier]["mem_mib"])


def scenario_params(task: dict, sid: str, duration_s: float) -> dict:
    slo = task["slo"][sid]
    p = {"id": sid, "duration_s": duration_s, "latency_cap_ms": slo["latency_cap_ms"],
         "percentile": slo.get("percentile", 99)}
    if sid == "S2":
        p.update(rate_tps=slo["base_rate_tps"], spike_multiplier=slo["spike_multiplier"],
                 spike_fraction=slo["spike_fraction"])
    else:
        p["rate_tps"] = slo["rate_tps"]
    return p


def bench_spec(task: dict, config_norm: dict, tier: str, scenarios: list[str], duration_s: float,
               seed: int, warmup_s: float, check_invariants: bool) -> dict:
    full_config = {**config_norm, **knobs.FIXED}
    spec = {
        "task_id": task["id"], "workload": task["workload"], "scale": task["scale"],
        "clients": task.get("clients", 16), "jobs": task.get("jobs", 2),
        "config": full_config, "tier": tier, "tier_spec": TIER_SPECS[tier], "loadgen_spec": LOADGEN_SPEC,
        "scenarios": [scenario_params(task, s, duration_s) for s in scenarios],
        "warmup_s": warmup_s, "seed": int(seed), "check_invariants": check_invariants,
    }
    spec["timeout_s"] = estimate_seconds(spec)
    return spec


def estimate_seconds(spec: dict) -> float:
    """Worst-case machine-seconds; used as the budget hold AND as the hard sandbox timeout."""
    per = sum(spec["warmup_s"] + s["duration_s"] + PER_SCENARIO_SLACK_S for s in spec["scenarios"])
    return START_OVERHEAD_S + per + (INVARIANT_CHECK_S if spec["check_invariants"] else 0)


def efficiency(stats: dict, tier: str, prices) -> float:
    """E_s = good transactions / infra cost ($) of the run (README 1.2)."""
    cost = prices.infra_cost(TIER_SPECS[tier], stats["duration_s"])
    return stats["n_good"] / cost if cost > 0 else 0.0


def hidden_seed(task: dict, scenario: str, repeat: int, salt: str) -> int:
    """Sealed seeds: same for every incumbent (comparable), never sent to loops."""
    h = hashlib.sha256(f"{salt}|{task['id']}|{scenario}|{repeat}".encode()).hexdigest()
    return int(h[:8], 16)
