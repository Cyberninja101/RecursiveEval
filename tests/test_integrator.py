"""Loop side of the integrator seam: fake integrator -> env.verify -> loop code -> LLM prompts."""
import json
import math

import httpx
import pytest
from fastapi.testclient import TestClient

from envs.postgres.backends.fake_integrator import FakeIntegrator
from harness.gateway import create_app
from harness.launchers import LocalProcessLauncher
from harness.orchestrator import Orchestrator
from harness.server import GatewayServer
from harness.trial import IntegratorBench, validate_trial_result
from loops.adas import helpers
from loops.adas.tuner_archive import DESIGNS
from tests.conftest import MODEL, FakeLLM

CODE = DESIGNS["propose_verify_refine"]["code"]
PLAN_SAMPLE = {  # verbatim from zenny-ron:benchmarks/postgres-environment-integration-plan.md
    "schema_version": 1, "trial_id": "trial-example", "task_id": "example-postgres", "task_revision": 1,
    "candidate_hash": "sha256:example", "mode": "dev", "status": "complete", "passed_targets": True,
    "score": {"value": 0.81, "version": 1}, "gates": {"correctness": True, "resource_limits": True},
    "metrics": {"p99_ms": 31.4, "goodput_tps": 103.8, "offered": 3200},
    "resources": {"tier": "M", "cpu_seconds": 18.2, "peak_memory_mib": 410},
    "time_s": {"setup": 4.2, "warmup": 5, "measurement": 30},
    "artifacts": {"client_log": "client.jsonl", "checks": "checks.json"},
}


def _orch(tmp_path, prices, faults=None):
    integ = FakeIntegrator(faults=faults)
    orch = Orchestrator(tmp_path / "runs", prices, IntegratorBench(integ), LocalProcessLauncher(allow_unsafe=True),
                        hidden_salt="test-salt", run_timeout_s=120)
    return orch, integ


def _client(app, run):
    return TestClient(app, headers={"Authorization": f"Bearer {run.key}"})


def _verify(c, **over):
    return c.post("/env/verify", json={"config": {"shared_buffers": "512MB"}, "tier": "M", "fidelity_s": 30, **over})


# ---- contract --------------------------------------------------------------------------------------------------
def test_plan_sample_is_a_valid_trial_result():
    assert validate_trial_result(PLAN_SAMPLE) == []


@pytest.mark.parametrize("mutate,expect", [
    (lambda r: r.pop("gates"), "gates"),
    (lambda r: r.update(status="done"), "unknown status"),
    (lambda r: r["metrics"].update(p99_ms=math.nan), "metrics.p99_ms"),
    (lambda r: r.update(score=0.81), "score"),
])
def test_invalid_trial_results_are_flagged(mutate, expect):
    r = json.loads(json.dumps(PLAN_SAMPLE))
    mutate(r)
    assert any(expect in p for p in validate_trial_result(r))


# ---- what env.verify returns ----------------------------------------------------------------------------------
def test_verify_returns_loop_view(tmp_path, prices, fake_llm):
    orch, integ = _orch(tmp_path, prices)
    app = create_app(orch, httpx.Client(transport=httpx.MockTransport(fake_llm), base_url="http://u"))
    run = orch.create_task_run("adas", CODE, "PG-02", budget_usd=2.0)
    r = _verify(_client(app, run)).json()
    assert r["schema"] == "allocbench.verify_result/1" and r["status"] == "complete" and r["ok"]
    assert r["scenarios_run"] == ["S1", "S2"] and len(integ.received) == 2          # one trial per scenario
    assert 0 < r["score"] <= 1 and r["gates_failed"] == []
    assert "S1: score" in r["summary"] and "S2: score" in r["summary"]
    assert "[setup] PostgreSQL 17 (fake)" in r["output"] and "shared_buffers" in r["output"]
    assert r["results"]["S1"]["E_dev"] > 0 and r["results"]["S1"]["score"] == r["results"]["S1"]["score"]
    flat = json.dumps(r)
    assert "artifacts" not in flat and "client.jsonl" not in flat and '"seed"' not in flat  # harness-only
    # charged from the trials' time_s, not a worst-case hold
    t = sum(sum(tr["time_s"].values()) for tr in [integ_r for integ_r in _trials(run).values()])
    assert r["machine_seconds"] == pytest.approx(t)
    assert r["usd_charged"] == pytest.approx(run.budget.spent) and r["usd_charged"] > 0
    # helpers read it
    assert helpers.score(r) == r["score"] and helpers.slo_ok(r) == r["passed"]
    b = helpers.brief(r)
    assert b["summary"] == r["summary"] and b["score"] == r["score"] and "[" in b["output_tail"]


def _trials(run):
    return json.loads((run.dir / "verify.jsonl").read_text().splitlines()[-1])["trials"]


def test_scores_differ_between_candidates(tmp_path, prices, fake_llm):
    orch, _ = _orch(tmp_path, prices)
    app = create_app(orch, httpx.Client(transport=httpx.MockTransport(fake_llm), base_url="http://u"))
    c = _client(app, orch.create_task_run("adas", CODE, "PG-01", budget_usd=2.0))
    good = _verify(c, config={"shared_buffers": "512MB", "max_wal_size": "4GB"}).json()["score"]
    bad = _verify(c, config={"shared_buffers": "128MB", "max_wal_size": "512MB"}, tier="L").json()["score"]
    assert good > bad > 0


def test_edits_pass_through_and_are_echoed(tmp_path, prices, fake_llm):
    orch, integ = _orch(tmp_path, prices)
    app = create_app(orch, httpx.Client(transport=httpx.MockTransport(fake_llm), base_url="http://u"))
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=2.0)
    c = _client(app, run)
    edits = [{"op": "write_file", "path": "conf.d/90-tuning.conf", "content": "work_mem = '16MB'\n"},
             {"op": "sql", "sql": "CREATE INDEX ON pgbench_accounts (bid);"}]
    r = _verify(c, edits=edits).json()
    assert integ.received[-1]["candidate"]["edits"] == edits
    assert "edit 1: op=write_file" in r["output"] and "edit 2: op=sql" in r["output"]
    assert r["config_hash"] != _verify(c).json()["config_hash"]  # edits change the candidate identity
    spent = run.budget.spent
    assert _verify(c, edits=[{"no_op": 1}]).status_code == 422 and run.budget.spent == spent  # free refusal


def test_gate_failure_zeroes_score_and_names_gate(tmp_path, prices, fake_llm):
    orch, _ = _orch(tmp_path, prices, faults={"correctness_fail": {1}})
    app = create_app(orch, httpx.Client(transport=httpx.MockTransport(fake_llm), base_url="http://u"))
    r = _verify(_client(app, orch.create_task_run("adas", CODE, "PG-01", budget_usd=2.0))).json()
    assert r["score"] == 0.0 and r["passed"] is False and r["gates_failed"] == ["correctness@S1"]
    assert "gates FAILED correctness" in r["summary"] and "correctness FAILED" in r["output"]


@pytest.mark.parametrize("fault,status", [("malformed", "infra_error"), ("raise", "infra_error"),
                                          ("infra_error", "infra_error"), ("candidate_error", "candidate_error"),
                                          ("timeout", "timeout")])
def test_failed_trials_return_200_not_500(tmp_path, prices, fake_llm, fault, status):
    orch, _ = _orch(tmp_path, prices, faults={fault: {1}})
    app = create_app(orch, httpx.Client(transport=httpx.MockTransport(fake_llm), base_url="http://u"))
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=2.0)
    resp = _verify(_client(app, run))
    assert resp.status_code == 200
    r = resp.json()
    assert r["ok"] is False and r["status"] == status and r["score"] == 0.0 and r["errors"]
    assert r["usd_charged"] > 0  # charged like any started verification (refund policy not decided)


def test_hidden_eval_runs_through_integrator(tmp_path, prices, fake_llm):
    orch, integ = _orch(tmp_path, prices)
    app = create_app(orch, httpx.Client(transport=httpx.MockTransport(fake_llm), base_url="http://u"))
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=2.0)
    _client(app, run).post("/env/submit", json={"config": {"shared_buffers": "512MB"}, "tier": "M"})
    orch.hidden.drain(run.run_id)
    inc = json.loads((run.dir / "incumbents.jsonl").read_text().splitlines()[0])
    assert inc["hidden"] == "done" and inc["E_mean"] > 0 and inc["gate_failures"] == []
    hidden = [t for t in integ.received if t["mode"] == "hidden"]
    assert len(hidden) == 3 and len({t["seed"] for t in hidden}) == 3  # 3 sealed repeats


# ---- end to end: loop process over HTTP --------------------------------------------------------------------------
READS_PROBE = """def forward(self, taskInfo, env):
    import json
    edits = [{"op": "write_file", "path": "conf.d/90-tuning.conf", "content": "work_mem = '16MB'"}]
    while True:
        r = env.verify({"shared_buffers": "512MB"}, "M", fidelity_s=10, edits=edits)
        print("READ " + json.dumps({"status": r.get("status"), "ok": r.get("ok"), "score": score(r),
                                     "passed": slo_ok(r), "gates_failed": r.get("gates_failed"),
                                     "summary": r.get("summary"), "has_output": "[setup]" in (r.get("output") or ""),
                                     "brief_keys": sorted(brief(r))}), flush=True)
"""


def _serve(orch, llm):
    server = GatewayServer(create_app(orch, httpx.Client(transport=httpx.MockTransport(llm), base_url="http://u")))
    orch.gateway_url = server.start()
    return server


def test_loop_process_reads_every_result_kind(tmp_path, prices):
    orch, _ = _orch(tmp_path, prices, faults={"correctness_fail": {2}, "malformed": {3}, "candidate_error": {4}})
    server = _serve(orch, FakeLLM())
    try:
        out = orch.run_task("adas", READS_PROBE, "PG-01", budget_usd=0.5, args={"model": MODEL})
    finally:
        server.stop()
    log = (orch.runs[out["run_id"]].dir / "loop.log").read_text()
    assert out["exit_code"] == 0 and "budget_exhausted" in log, log
    reads = [json.loads(line[5:]) for line in log.splitlines() if line.startswith("READ ")]
    assert len(reads) >= 5
    ok, gate, malformed, cand = reads[:4]
    assert ok["status"] == "complete" and ok["score"] > 0 and ok["has_output"] and "summary" in ok["brief_keys"]
    assert gate["score"] == 0 and gate["gates_failed"] == ["correctness@S1"] and not gate["passed"]
    assert malformed["status"] == "infra_error" and malformed["ok"] is False   # loop kept running
    assert cand["status"] == "candidate_error" and cand["has_output"]
    assert reads[4]["status"] == "complete"


def test_seed_tuner_feeds_verification_back_into_prompts(tmp_path, prices):
    orch, _ = _orch(tmp_path, prices, faults={"correctness_fail": {2}})
    llm = FakeLLM()
    server = _serve(orch, llm)
    try:
        out = orch.run_task("adas", CODE, "PG-01", budget_usd=1.0, args={"model": MODEL})
    finally:
        server.stop()
    run = orch.runs[out["run_id"]]
    assert out["exit_code"] == 0 and "budget_exhausted" in (run.dir / "loop.log").read_text()
    verifies = [json.loads(l) for l in (run.dir / "verify.jsonl").read_text().splitlines()]
    assert len(verifies) >= 3 and out["n_hidden_done"] >= 1
    prompts = [json.dumps(b["messages"]) for b in llm.requests]
    # the proposal after verify #2 sees verify #2's failed gate and zero score; earlier summaries persist
    assert any('\\"gates_failed\\": [\\"correctness@S1\\"]' in p for p in prompts[2:])
    assert any("S1: score" in p and "targets" in p for p in prompts[1:])
    assert not any("client.jsonl" in p or "artifacts" in p for p in prompts)  # harness-only fields never leak
