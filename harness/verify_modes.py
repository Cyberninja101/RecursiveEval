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


def run(bench, spec: dict, mode: str, best_so_far: float | None, score_of, paid_trial=None) -> tuple[dict, dict]:
    """-> (chosen run output, info). info["trial_machine_seconds"][i] is what trial i cost.

    paid_trial(first) runs ONE trial and charges it (reserve one worst-case hold -> run -> settle the actual cost),
    returning its output, or None when the budget cannot hold another trial (first=True raises instead: 402).
    Trials run one after another, so a mode never needs more than one trial's worst-case hold of headroom: heavy
    pays for all 3 trials while ~3 actual trial costs remain, and only the last verify of a run can come up short.
    Without paid_trial (unit tests): trials just run."""
    m = MODES[mode]
    trial = paid_trial or (lambda first=False: _safe(bench, spec))
    outs = [trial(True)]
    while len(outs) < m["repeats"]:
        o = trial(False)
        if o is None:
            break
        outs.append(o)
    scores = [score_of(o) for o in outs]
    confirmed = None
    if len(outs) > 1:
        chosen = sorted(range(len(outs)), key=lambda i: scores[i])[(len(outs) - 1) // 2]  # median; of 2, the lower
    else:
        chosen = 0
        if m["confirm_improvements"] and scores[0] > (best_so_far if best_so_far is not None else 0.0) \
                and outs[0].get("status") not in ("infra_error",):
            o = trial(False)
            confirmed = o is not None
            if o is not None:
                outs.append(o)
                scores.append(score_of(o))
                chosen = min(range(2), key=lambda i: scores[i])
    ms = [min(float(o.get("machine_seconds", spec["timeout_s"])), spec["timeout_s"]) for o in outs]
    return outs[chosen], {"verify_mode": mode, "n_trials": len(outs), "trial_scores": scores,
                          "trial_machine_seconds": ms, "machine_seconds": sum(ms), "chosen": chosen,
                          "short": len(outs) < m["repeats"], "confirmation_skipped": confirmed is False}
