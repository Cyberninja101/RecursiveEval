"""Ablation mechanisms: verify modes (harness/verify_modes.py) and DGM meta modes (harness/dgm.py META_MODES)."""
import json

import pytest

from envs.postgres.backends.fake_fanout import FakeFanoutBench
from harness import verify_modes
from harness.dgm import META_MODES, max_evals
from tests.conftest import NAIVE_SQL, REFERENCE_SQL
from tests.test_dgm import DGMFakeLLM, _dgm, _env_client, _orch, _v


class Counting:
    def __init__(self, scores):
        self.scores, self.n = list(scores), 0

    def run(self, spec):
        s = self.scores[min(self.n, len(self.scores) - 1)]
        self.n += 1
        return {"ok": True, "score": s, "machine_seconds": 10.0, "scenarios": {}}


def test_verify_mode_trial_counts_and_choice():
    spec = {"timeout_s": 100}
    score = lambda o: o["score"]
    out, info = verify_modes.run(Counting([0.5]), spec, "current", None, score)
    assert info["n_trials"] == 1 and info["machine_seconds"] == 10.0
    # plus: no confirmation when the trial does not beat the best so far
    out, info = verify_modes.run(Counting([0.4]), spec, "plus", 0.6, score)
    assert info["n_trials"] == 1
    # plus: an apparent improvement is re-measured; the worse of the two is reported
    out, info = verify_modes.run(Counting([0.9, 0.7]), spec, "plus", 0.6, score)
    assert info["n_trials"] == 2 and out["score"] == 0.7 and info["machine_seconds"] == 20.0
    # heavy: 3 trials, median reported
    b = Counting([0.2, 0.9, 0.5])
    out, info = verify_modes.run(b, spec, "heavy", None, score)
    assert info["n_trials"] == 3 and sorted(info["trial_scores"]) == [0.2, 0.5, 0.9] and out["score"] == 0.5
    assert [verify_modes.max_trials(m) for m in ("current", "plus", "heavy")] == [1, 2, 3]


@pytest.mark.parametrize("mode,trials", [("current", 1), ("heavy", 3)])
def test_verify_mode_charges_every_trial(tmp_path, prices, fake_llm, mode, trials):
    orch, bench = _orch(tmp_path, prices, FakeFanoutBench(noise=0))
    orch.verify_mode = mode
    c, run = _env_client(orch, fake_llm)
    r = _v(c, REFERENCE_SQL).json()
    assert r["status"] == "complete" and r["score"] > 0.9
    rows = [json.loads(x) for x in (run.dir / "ledger.jsonl").read_text().splitlines()]
    v = [x for x in rows if x["kind"] == "verify"][-1]
    assert v["n_trials"] == trials and v["verify_mode"] == mode and len(bench.received) == trials
    assert r["usd_charged"] == pytest.approx(prices.verify_cost(
        {"vcpu": 1, "mem_mib": 1024}, {"vcpu": 1, "mem_mib": 1024}, v["units"]), rel=1e-6)


def test_verify_plus_confirms_only_improvements(tmp_path, prices, fake_llm):
    orch, bench = _orch(tmp_path, prices, FakeFanoutBench(noise=0))
    orch.verify_mode = "plus"
    c, run = _env_client(orch, fake_llm)
    _v(c, NAIVE_SQL)            # first verify beats "nothing": confirmed (2 trials)
    _v(c, NAIVE_SQL)            # same score: not an improvement (1 trial)
    _v(c, REFERENCE_SQL)        # improvement: confirmed (2 trials)
    rows = [json.loads(x) for x in (run.dir / "verify.jsonl").read_text().splitlines()]
    assert [r["verify_mode"]["n_trials"] for r in rows] == [2, 1, 2]


def test_meta_modes_table():
    assert [max_evals(m) for m in ("current", "plus", "heavy")] == [1, 2, 3]
    assert META_MODES["heavy"]["evals"] == 3


def test_dgm_meta_heavy_evaluates_each_child_three_times(tmp_path, prices):
    out, dgm, _ = _dgm(tmp_path, prices, DGMFakeLLM(), generations=1, meta_mode="heavy", meta_budget_usd=12.0)
    g = dgm.agents["g1_0"]
    assert g["n_evals"] == 3 and len(g["fitness_evals"]) == 3
    assert g["fitness"] == pytest.approx(sum(g["fitness_evals"]) / 3)
    assert (dgm.dir / "agents" / "g1_0" / "eval_r2").is_dir() and out["meta_mode"] == "heavy"
    assert dgm.agents["initial"].get("n_evals") is None  # the initial agent: always one evaluation


def test_dgm_meta_plus_confirms_improving_child(tmp_path, prices):
    out, dgm, _ = _dgm(tmp_path, prices, DGMFakeLLM(), generations=1, meta_mode="plus", meta_budget_usd=12.0)
    g, init = dgm.agents["g1_0"], dgm.agents["initial"]
    assert g["fitness_evals"][0] > init["fitness"] and g["n_evals"] == 2  # the rewrite improved: confirmed


def test_verify_modes_pay_per_trial_and_degrade_at_budget_end():
    spec, score = {"timeout_s": 100}, (lambda o: o["score"])
    b = Counting([0.2, 0.9])
    grants = iter([True, True, False])  # heavy: the budget holds 2 of 3 trials

    def paid(first):
        return b.run(spec) if next(grants) else None
    out, info = verify_modes.run(b, spec, "heavy", None, score, paid)
    assert info["n_trials"] == 2 and info["short"] and out["score"] == 0.2  # of two, the lower
    out, info = verify_modes.run(Counting([0.9]), spec, "plus", 0.5, score,
                                 lambda first: Counting([0.9]).run(spec) if first else None)
    assert info["n_trials"] == 1 and info["confirmation_skipped"]


def test_heavy_runs_all_trials_with_one_hold_of_headroom(tmp_path, prices, fake_llm):
    from envs.postgres import family
    orch, bench = _orch(tmp_path, prices, FakeFanoutBench(noise=0))
    orch.verify_mode = "heavy"
    c, run = _env_client(orch, fake_llm)
    assert _v(c, REFERENCE_SQL).status_code == 200
    rows = [json.loads(x) for x in (run.dir / "ledger.jsonl").read_text().splitlines()]
    three_trials = [x for x in rows if x["kind"] == "verify"][-1]["usd"]
    spec = family.bench_spec(run.task, {}, "S", ["S1"], 10, 0, run.task["warmup_s"], check_invariants=False,
                             bundle_path="x.sql")
    hold = prices.verify_cost(family.TIER_SPECS["S"], family.LOADGEN_SPEC, spec["timeout_s"])
    assert 3 * hold > hold + three_trials  # up-front holds for 3 trials would not fit the headroom below
    # headroom: ONE hold + the actual cost of 3 trials. Up-front holds (3 x hold) would not fit; sequential ones do.
    run.budget.limit = run.budget.spent + hold + three_trials
    r = _v(c, REFERENCE_SQL)
    last = [json.loads(x) for x in (run.dir / "verify.jsonl").read_text().splitlines()][-1]
    assert r.status_code == 200 and last["verify_mode"]["n_trials"] == 3 and not last["verify_mode"]["short"]
    assert run.budget.reserved == 0


def test_verify_plus_fits_a_budget_of_one_hold(tmp_path, prices, fake_llm):
    orch, bench = _orch(tmp_path, prices, FakeFanoutBench(noise=0))
    orch.verify_mode = "heavy"
    c, run = _env_client(orch, fake_llm)
    run.budget.limit = 0.2  # about one worst-case hold: heavy must still run (1 trial), not 402
    r = _v(c, REFERENCE_SQL)
    assert r.status_code == 200, r.text
    rows = [json.loads(x) for x in (run.dir / "verify.jsonl").read_text().splitlines()]
    assert rows[-1]["verify_mode"]["n_trials"] >= 1 and run.budget.reserved == 0
