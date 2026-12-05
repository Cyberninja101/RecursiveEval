"""Measurement-noise check (README V1): separate MEASUREMENT noise from WORKLOAD spread.

  same-seed:   k trials of one candidate at ONE sealed hidden seed (identical workload, hidden params, data):
               any spread is the measurement itself (host, scheduler, warm-up). Run it on the bench you score on.
  cross-seed:  one trial per sealed seed (hidden params differ per seed): robustness of the candidate,
               not noise. The 7x E_default gap seen across two salts lives here.

q-noise = sd(E same-seed) / (E_ref - E_default): compare with the card's noise_band_q.
Writes <runs>/_calibration/<task>.noise.json.
"""
from __future__ import annotations

import hashlib
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from envs.postgres import family
from harness import REPO_ROOT


def _candidates(task: dict) -> dict[str, tuple[str, dict, str | None]]:
    """name -> (tier, config, candidate path). Default on the default tier; reference (bundle or policy, plus the
    card's reference_config) on the smallest tier (the calibrated E_ref tier for both design tasks)."""
    c = task.get("candidate") or {}
    out = {"default": (task["default_tier"], {}, family.default_candidate_path(task))}
    ref = c.get("reference_bundle") or c.get("reference_policy")
    if ref:
        cfg, _ = family.check_gates(c.get("reference_config") or {}, task["tiers"][0], task)
        out["reference"] = (task["tiers"][0], cfg, str((REPO_ROOT / ref).resolve()))
    return out


def _spec(task, tier, cfg, seed, path, duration_s):
    return family.bench_spec(task, cfg, tier, list(task["scenarios"]), duration_s, seed, task["warmup_s"],
                             check_invariants=True, bundle_path=path)


def _stats(xs: list[float]) -> dict:
    xs = [x for x in xs if x is not None]
    if not xs:
        return {"n": 0}
    m = statistics.mean(xs)
    sd = statistics.stdev(xs) if len(xs) > 1 else 0.0
    return {"n": len(xs), "mean": m, "sd": sd, "cv": (sd / m) if m else None, "min": min(xs), "max": max(xs),
            "values": xs}


def noise_check(bench, prices, task: dict, salt: str, runs_root: Path, k: int = 5, n_seeds: int = 5,
                duration_s: int | None = None, workers: int = 10) -> dict:
    duration_s = duration_s or task["hidden_eval"]["duration_s"]
    sid = task["scenarios"][0]
    t0 = time.time()
    jobs = []  # (candidate, kind, index, spec)
    for name, (tier, cfg, path) in _candidates(task).items():
        seed0 = family.hidden_seed(task, sid, 0, salt)
        jobs += [(name, "same_seed", i, _spec(task, tier, cfg, seed0, path, duration_s)) for i in range(k)]
        jobs += [(name, "cross_seed", r, _spec(task, tier, cfg, family.hidden_seed(task, sid, r, salt), path,
                                                duration_s)) for r in range(n_seeds)]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        outs = list(ex.map(lambda j: bench.run(j[3]), jobs))
    res: dict = {}
    machine_s = 0.0
    for (name, kind, i, spec), out in zip(jobs, outs):
        machine_s += float(out.get("machine_seconds") or 0)
        st = (out.get("scenarios") or {}).get(sid)
        E = family.efficiency(st, spec["tier"], prices) if st else None
        score = family.norm_score(st, spec["tier"], task, prices) if st else None
        r = res.setdefault(name, {"tier": spec["tier"], "same_seed": [], "cross_seed": []})
        r[kind].append({"E": E, "score": score, "status": out.get("status"),
                        "invariant_ok": bool((out.get("invariant") or {}).get("ok")),
                        "modal": out.get("modal")})
    for name, r in res.items():
        for kind in ("same_seed", "cross_seed"):
            r[f"{kind}_E"] = _stats([x["E"] for x in r[kind]])
            r[f"{kind}_score"] = _stats([x["score"] for x in r[kind]])
    out = {"task_id": task["id"], "k": k, "n_seeds": n_seeds, "duration_s": duration_s,
           "salt_sha": hashlib.sha256(salt.encode()).hexdigest()[:12], "candidates": res,
           "machine_seconds": machine_s, "wall_s": time.time() - t0,
           "noise_band_q": task.get("noise_band_q")}
    if "reference" in res and res["default"]["same_seed_E"].get("n") and res["reference"]["same_seed_E"].get("n"):
        span = res["reference"]["same_seed_E"]["mean"] - res["default"]["same_seed_E"]["mean"]
        sd = max(res["reference"]["same_seed_E"]["sd"], res["default"]["same_seed_E"]["sd"])
        out["q_noise_sd"] = (sd / span) if span > 0 else None
        out["within_noise_band"] = (out["q_noise_sd"] is not None and task.get("noise_band_q") is not None
                                    and out["q_noise_sd"] <= task["noise_band_q"])
    d = Path(runs_root) / "_calibration"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{task['id']}.noise.json").write_text(json.dumps(out, indent=2, default=str))
    return out
