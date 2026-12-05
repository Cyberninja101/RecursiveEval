"""End to end over real HTTP: gateway thread + loop subprocess + scripted upstream + fake bench."""
import json

import pytest

from harness.server import GatewayServer
from loops.adas.tuner_archive import DESIGNS
from tests.conftest import MODEL


@pytest.fixture
def served(orch, app):
    server = GatewayServer(app)
    orch.gateway_url = server.start()
    yield orch
    server.stop()


def _log(path):
    return path.read_text() if path.exists() else ""


@pytest.mark.parametrize("design", list(DESIGNS))
def test_seed_tuner_runs_until_budget_refused(served, design):
    out = served.run_task("adas", DESIGNS[design]["code"], "PG-01", budget_usd=1.0, args={"model": MODEL})
    run_dir = served.runs[out["run_id"]].dir
    log = _log(run_dir / "loop.log")
    assert out["status"] == "exited" and out["exit_code"] == 0, log
    assert "budget_exhausted" in log
    l2 = out["layer2"]
    assert 0 < l2["total_usd"] <= 1.0 + 1e-9
    assert l2["llm_calls"] > 0 and out["verify_diagnostics"]["n_verify"] > 0
    assert l2["buckets_usd"]["meta"] == 0 and l2["by_phase_usd"].keys() == {"task"}
    assert out["n_hidden_done"] >= 1 and out["final"]["E_mean"] > 0
    assert all(p.startswith("tuner:") for p in l2["llm_usd_by_purpose"])
    if design == "screen_then_confirm":
        assert set(out["verify_diagnostics"]["fidelity_mix_usd_share"]) >= {"10", "120"}


def test_improver_generation(served):
    out = served.run_improver("adas", ["PG-01"], 3.0, args={
        "model": MODEL, "n_candidates": 1, "seed_designs": ["propose_verify_refine", "analyst_then_propose"],
        "child_budget_usd": 0.5, "child_args": {"model": MODEL}})
    run = served.runs[out["run_id"]]
    assert out["exit_code"] == 0, _log(run.dir / "loop.log")
    assert out["n_candidates"] == 3  # 2 seeds + 1 proposed
    assert all(a["fitness"] is not None for a in out["archive"])
    assert out["result"]["name"] and (run.dir / "result_loop.py").exists()
    spend = out["meta_spend_usd"]
    assert spend["improver_llm"] > 0 and spend["candidate_runs"] > 0
    assert spend["total"] == pytest.approx(run.budget.spent) and spend["total"] <= 3.0
    purposes = out["improver_layer2"]["llm_usd_by_purpose"]
    assert {"meta:propose", "meta:reflect1", "meta:reflect2"} <= set(purposes)
    child_rows = [json.loads(l) for p in (run.dir / "candidates").rglob("ledger.jsonl")
                  for l in p.read_text().splitlines()]
    assert child_rows and all(r["phase"] == "meta" and r["parent_id"] == run.run_id for r in child_rows)


VALID = DESIGNS["propose_verify_refine"]["code"]
BAD_SIGNATURE = "def forward(self, taskInfo):\n    pass\n"
CRASHES = "def forward(self, taskInfo, env):\n    raise RuntimeError('boom')\n"


def test_improver_debug_path(orch):
    import httpx

    from harness.gateway import create_app
    from tests.conftest import FakeLLM

    # meta calls: propose, reflect1, reflect2 (bad signature: free static fail), debug1 (crashes: paid),
    # debug2 (valid: paid)
    llm = FakeLLM(meta_codes=[VALID, VALID, BAD_SIGNATURE, CRASHES, VALID])
    server = GatewayServer(create_app(orch, httpx.Client(transport=httpx.MockTransport(llm), base_url="http://u")))
    orch.gateway_url = server.start()
    try:
        out = orch.run_improver("adas", ["PG-01"], 5.0, args={
            "model": MODEL, "n_candidates": 1, "evaluate_initial": False, "debug_max": 2,
            "child_budget_usd": 0.3, "child_args": {"model": MODEL}})
    finally:
        server.stop()
    run = orch.runs[out["run_id"]]
    assert out["exit_code"] == 0, _log(run.dir / "loop.log")
    assert out["n_candidates"] == 2  # static failure never launched a run
    crashed, ok = out["archive"]
    assert crashed["fitness"] == 0.0 and ok["fitness"] > 0
    assert "meta:debug" in out["improver_layer2"]["llm_usd_by_purpose"]
    assert out["result"]["fitness"] == ok["fitness"]


def test_killed_improver_summary_accounts_for_all_spend(orch, app):
    orch.improver_timeout_s = 2.5  # kill mid-search
    server = GatewayServer(app)
    orch.gateway_url = server.start()
    try:
        out = orch.run_improver("adas", ["PG-01", "PG-02"], 50.0, args={
            "model": MODEL, "n_candidates": 5, "child_budget_usd": 1.0, "child_args": {"model": MODEL}})
    finally:
        server.stop()
    run = orch.runs[out["run_id"]]
    assert out["status"].startswith("timeout")
    assert out["meta_spend_usd"]["total"] == pytest.approx(run.budget.spent)
    assert all(orch.runs[c].status != "running" for c in run.children)


def test_improver_refuses_held_out_tasks(orch):
    with pytest.raises(ValueError, match="split"):
        orch.create_improver_run("adas", ["PG-01", "PG-04"], 1.0)
    with pytest.raises(ValueError, match="split"):
        orch.create_task_run("adas", VALID, "PG-04", phase="meta")


def test_meta_budget_is_hard(served):
    out = served.run_improver("adas", ["PG-01"], 0.8, args={
        "model": MODEL, "n_candidates": 3, "seed_designs": ["propose_verify_refine", "screen_then_confirm"],
        "child_budget_usd": 0.5, "child_args": {"model": MODEL}})
    run = served.runs[out["run_id"]]
    assert "meta budget exhausted" in _log(run.dir / "loop.log")
    assert out["meta_spend_usd"]["total"] <= 0.8 + 1e-9
