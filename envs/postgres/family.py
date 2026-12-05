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
DESIGN_SETUP_S = 60        # design tasks: setup + data seed + bundle load (measured ~5 s at card params)
DESIGN_GRADE_S = 30        # per scenario: settle-feed reads + oracle grading
POLICY_SETUP_S = 30        # policy tasks: proxy start on top of DESIGN_SETUP_S (measured: data load ~3 s, policy load <0.1 s)


def load_task(task_id: str) -> dict:
    return yaml.safe_load((TASK_DIR / f"{task_id}.yaml").read_text())


def list_tasks() -> list[str]:
    return sorted(p.stem for p in TASK_DIR.glob("*.yaml"))


def public_task_view(task: dict) -> dict:
    """Task card as shown to loops: no hidden-eval seeds or reference values."""
    t = copy.deepcopy(task)
    t.pop("reference", None)
    t.pop("noise_band_q", None)
    t.pop("hidden_params", None)  # sealed workload ranges: the loop must measure, not read them
    cand = t.get("candidate")
    if cand and cand["kind"] == "scheduling_policy":  # policy task: contract, task doc, default policy only
        t["task_doc"] = (REPO_ROOT / cand["task_doc"]).read_text()
        t["candidate"] = {"kind": cand["kind"], "max_policy_bytes": cand["max_policy_bytes"],
                          "interface": cand["interface"],
                          "default_policy_py": (REPO_ROOT / cand["default_policy"]).read_text(),
                          "how_to_submit": "pass policy_py=<Python source> to env.verify / env.submit; "
                                           "omitted = default_policy_py"}
    elif cand:  # design task: show the contract, the task doc and the default bundle; never the reference
        t["task_doc"] = (REPO_ROOT / cand["task_doc"]).read_text()
        t["candidate"] = {"kind": cand["kind"], "max_bundle_bytes": cand["max_bundle_bytes"],
                          "interface": cand["interface"],
                          "default_bundle_sql": (REPO_ROOT / cand["default_bundle"]).read_text(),
                          "how_to_submit": "pass bundle_sql=<SQL text> to env.verify / env.submit; "
                                           "omitted = default_bundle_sql"}
    he = t.get("hidden_eval", {})
    he.pop("seed_salt", None)
    t["tier_specs"] = {k: TIER_SPECS[k] for k in task["tiers"]}
    t["action_space"] = knobs.allowlist_view({k: TIER_SPECS[k]["mem_mib"] for k in task["tiers"]})
    return t


def config_hash(config: dict, tier: str, edits: list | None = None, bundle_sha: str | None = None) -> str:
    key = [tier, config] if not edits else [tier, config, edits]
    if bundle_sha:
        key.append(bundle_sha)
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:12]


def check_gates(config: dict, tier: str, task: dict) -> tuple[dict, list[str]]:
    """G3 (allowlist/range) + G4 (tier from menu). Returns (normalized config, violations)."""
    if tier not in task["tiers"]:
        return {}, [f"G4: tier {tier!r} not in task menu {task['tiers']}"]
    return knobs.check_and_normalize(config, TIER_SPECS[tier]["mem_mib"])


def is_design(task: dict) -> bool:
    return (task.get("candidate") or {}).get("kind") == "sql_bundle"


def is_policy(task: dict) -> bool:
    return (task.get("candidate") or {}).get("kind") == "scheduling_policy"


def default_candidate_path(task: dict) -> str | None:
    """Absolute path of the card's default candidate artifact (bundle or policy); None for knob tasks."""
    if is_design(task):
        return str((REPO_ROOT / task["candidate"]["default_bundle"]).resolve())
    if is_policy(task):
        return str((REPO_ROOT / task["candidate"]["default_policy"]).resolve())
    return None


def check_candidate(task: dict, bundle_sql=None, policy_py=None) -> tuple[str | None, list[str]]:
    """(candidate text to run, problems) for any task kind: SQL bundle, scheduling policy, or none (knob task)."""
    if not is_policy(task):
        bundle, bad = check_bundle(task, bundle_sql)
        return bundle, bad + (["this task does not take a policy_py"] if policy_py is not None else [])
    bad = ["this task does not take a SQL bundle"] if bundle_sql is not None else []
    if policy_py is None:
        return (REPO_ROOT / task["candidate"]["default_policy"]).read_text(), bad
    if not isinstance(policy_py, str) or not policy_py.strip():
        return None, bad + ["policy_py must be a non-empty string"]
    cap = task["candidate"]["max_policy_bytes"]
    if len(policy_py.encode()) > cap:
        return None, bad + [f"policy_py is larger than {cap} bytes"]
    if "\x00" in policy_py:
        return None, bad + ["policy_py contains a NUL byte"]
    return policy_py, bad


def check_bundle(task: dict, bundle_sql) -> tuple[str | None, list[str]]:
    """(bundle text to run, problems). Design tasks: omitted = the card's default bundle."""
    if not is_design(task):
        return None, (["this task does not take a SQL bundle"] if bundle_sql is not None else [])
    if bundle_sql is None:
        return (REPO_ROOT / task["candidate"]["default_bundle"]).read_text(), []
    if not isinstance(bundle_sql, str) or not bundle_sql.strip():
        return None, ["bundle_sql must be a non-empty string"]
    cap = task["candidate"]["max_bundle_bytes"]
    if len(bundle_sql.encode()) > cap:
        return None, [f"bundle_sql is larger than {cap} bytes"]
    if "\x00" in bundle_sql:
        return None, ["bundle_sql contains a NUL byte"]
    return bundle_sql, []


def bundle_sha(text: str | None) -> str | None:
    return hashlib.sha256(text.encode()).hexdigest()[:16] if text is not None else None


def hidden_params(task: dict, seed: int) -> dict:
    """Sealed runs draw each hidden param uniformly from its range (ints stay ints), per hidden seed."""
    import random
    rng = random.Random(seed)
    out = {}
    for k, rng_spec in sorted((task.get("hidden_params") or {}).items()):
        if any(not isinstance(v, (int, float)) for v in rng_spec):  # list of choices, e.g. noisy_mode
            out[k] = rng.choice(list(rng_spec))
            continue
        lo, hi = rng_spec
        out[k] = rng.randint(lo, hi) if isinstance(lo, int) and isinstance(hi, int) else round(rng.uniform(lo, hi), 4)
    return out


def scenario_params(task: dict, sid: str, duration_s: float) -> dict:
    slo = task["slo"][sid]
    p = {"id": sid, "duration_s": duration_s, "latency_cap_ms": slo["latency_cap_ms"],
         "percentile": slo.get("percentile", 99)}
    if "freshness_s" in slo:
        p["freshness_s"] = slo["freshness_s"]
    if sid == "S2":
        p.update(rate_tps=slo["base_rate_tps"], spike_multiplier=slo["spike_multiplier"],
                 spike_fraction=slo["spike_fraction"])
    else:
        p["rate_tps"] = slo["rate_tps"]
    return p


def bench_spec(task: dict, config_norm: dict, tier: str, scenarios: list[str], duration_s: float,
               seed: int, warmup_s: float, check_invariants: bool, edits: list | None = None,
               bundle_path: str | None = None) -> dict:
    full_config = {**config_norm, **knobs.FIXED}
    spec = {
        "task_id": task["id"], "workload": task["workload"], "scale": task["scale"],
        "clients": task.get("clients", 16), "jobs": task.get("jobs", 2),
        "config": full_config, "tier": tier, "tier_spec": TIER_SPECS[tier], "loadgen_spec": LOADGEN_SPEC,
        "scenarios": [scenario_params(task, s, duration_s) for s in scenarios],
        "warmup_s": warmup_s, "seed": int(seed), "check_invariants": check_invariants, "edits": edits,
    }
    if is_design(task) or is_policy(task):  # `bundle_path` = the candidate artifact (SQL bundle or policy .py)
        spec.update(params=dict(task.get("params") or {}), thresholds=dict(task.get("thresholds") or {}))
        if is_policy(task):
            spec["policy_path"] = bundle_path
        else:
            spec.update(bundle_path=bundle_path, settle_s=task.get("settle_s", 5))
        if check_invariants:  # sealed run: hidden workload shape
            spec["params"].update(hidden_params(task, seed))
        spec["mode"] = "hidden" if check_invariants else "dev"
    spec["timeout_s"] = estimate_seconds(spec)
    return spec


def estimate_seconds(spec: dict) -> float:
    """Worst-case machine-seconds; used as the budget hold AND as the hard sandbox timeout."""
    per = sum(spec["warmup_s"] + s["duration_s"] + PER_SCENARIO_SLACK_S + spec.get("settle_s", 0)
              for s in spec["scenarios"])
    design = (DESIGN_SETUP_S + DESIGN_GRADE_S * len(spec["scenarios"])
              if spec.get("bundle_path") or spec.get("policy_path") else 0)
    if spec.get("policy_path"):  # multitenant: 1.6M-row seed, proxy start + policy load wait (verify.py: up to 120 s)
        design += POLICY_SETUP_S
    return START_OVERHEAD_S + per + design + (INVARIANT_CHECK_S if spec["check_invariants"] else 0)


def efficiency(stats: dict, tier: str, prices) -> float:
    """E_s = good transactions / infra cost ($) of the run (README 1.2)."""
    cost = prices.infra_cost(TIER_SPECS[tier], stats["duration_s"])
    return stats["n_good"] / cost if cost > 0 else 0.0


def norm_score(stats: dict, tier: str, task: dict, prices) -> float:
    """0..1 share of the best possible efficiency: on-time fraction of offered transactions x
    (cheapest task tier price / this tier's price). Equals E / E_ceiling for the same duration."""
    sched = max(stats.get("n_offered") or 0, stats.get("n_scheduled") or 0)  # offered = rate x duration
    if not sched:
        return 0.0
    cheapest = min(prices.infra_cost(TIER_SPECS[t], 3600) for t in task["tiers"])
    return min(1.0, stats["n_good"] / sched) * cheapest / prices.infra_cost(TIER_SPECS[tier], 3600)


def hidden_seed(task: dict, scenario: str, repeat: int, salt: str) -> int:
    """Sealed seeds: same for every incumbent (comparable), never sent to loops."""
    h = hashlib.sha256(f"{salt}|{task['id']}|{scenario}|{repeat}".encode()).hexdigest()
    return int(h[:8], 16)
