"""Ablation: verification mechanisms of the loop's env.verify (harness side; the benchmark's verifier is untouched).

Every mode runs the SAME spec (same dev seed), so extra trials re-measure the same workload, and every trial
is charged to the loop's budget. The verify response format is unchanged; only `verify_mode` / `n_trials` are
added to the harness ledger and verify log.

  current  one trial (what the loop asked for).
  plus     a little more expensive: when a trial beats the run's best verify score so far, one confirmation
           trial re-measures it and the WORSE of the two is reported (guards against lucky noise).
           Cost = 1 + (share of verifies that look like improvements).
  heavy    very expensive: every verify is 3 trials, the median-score trial is reported.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

MODES = {
    "current": {"repeats": 1, "confirm_improvements": False},
    "plus": {"repeats": 1, "confirm_improvements": True},
    "heavy": {"repeats": 3, "confirm_improvements": False},
}


def max_trials(mode: str) -> int:
    m = MODES[mode]
    return m["repeats"] + (1 if m["confirm_improvements"] else 0)


def _safe(bench, spec):
    try:
        return bench.run(spec)
    except Exception as e:  # unknown duration: the caller charges the full timeout
        return {"ok": False, "scenarios": {}, "errors": [f"{type(e).__name__}: {e}"],
                "machine_seconds": spec["timeout_s"]}


def run(bench, spec: dict, mode: str, best_so_far: float | None, score_of) -> tuple[dict, dict]:
    """-> (chosen run output, info). info["machine_seconds"] is the total over all trials (what gets charged)."""
    m = MODES[mode]
    n = m["repeats"]
    if n == 1:
        outs = [_safe(bench, spec)]
    else:
        with ThreadPoolExecutor(max_workers=n) as ex:
            outs = list(ex.map(lambda _: _safe(bench, spec), range(n)))
    scores = [score_of(o) for o in outs]
    if n > 1:
        chosen = sorted(range(n), key=lambda i: scores[i])[n // 2]
    else:
        chosen = 0
        if m["confirm_improvements"] and scores[0] > (best_so_far if best_so_far is not None else 0.0) \
                and outs[0].get("status") not in ("infra_error",):
            outs.append(_safe(bench, spec))
            scores.append(score_of(outs[-1]))
            chosen = min(range(2), key=lambda i: scores[i])
    ms = [min(float(o.get("machine_seconds", spec["timeout_s"])), spec["timeout_s"]) for o in outs]
    return outs[chosen], {"verify_mode": mode, "n_trials": len(outs), "trial_scores": scores,
                          "trial_machine_seconds": ms, "machine_seconds": sum(ms), "chosen": chosen}
