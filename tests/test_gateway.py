import json

import httpx
import pytest
from fastapi.testclient import TestClient

from harness.gateway import create_app
from loops.adas.tuner_archive import DESIGNS
from tests.conftest import MODEL

CODE = DESIGNS["propose_verify_refine"]["code"]


def _client(app, run):
    return TestClient(app, headers={"Authorization": f"Bearer {run.key}"})


def _chat(c, **over):
    body = {"model": MODEL, "max_tokens": 512, "messages": [{"role": "user", "content": "hi"}], **over}
    return c.post("/v1/chat/completions", json=body)


def _rows(run):
    return [json.loads(l) for l in (run.dir / "ledger.jsonl").read_text().splitlines()]


def test_llm_call_metered_into_read_and_think(app, orch, prices):
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=1.0)
    r = _chat(_client(app, run))
    assert r.status_code == 200
    rows = _rows(run)
    assert [x["kind"] for x in rows] == ["read", "think"]
    u = r.json()["usage"]
    read, think = prices.llm_cost(MODEL, u["prompt_tokens"], u["prompt_tokens_details"]["cached_tokens"],
                                  u["completion_tokens"])
    assert rows[0]["usd"] == pytest.approx(read) and rows[1]["usd"] == pytest.approx(think)
    assert all(x["phase"] == "task" and x["run_id"] == run.run_id for x in rows)
    assert run.budget.spent == pytest.approx(read + think) and run.budget.reserved == pytest.approx(0)


@pytest.mark.parametrize("over,code", [
    ({"stream": True}, 400),
    ({"model": "openai/unpriced"}, 400),
    ({"max_tokens": None}, 400),
    ({"web_search_options": {}}, 400),     # unknown field: could change cost unseen
])
def test_refuses_unmeterable_requests(app, orch, over, code):
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=1.0)
    assert _chat(_client(app, run), **over).status_code == code
    assert run.budget.spent == 0 and not (run.dir / "ledger.jsonl").read_text()


def test_budget_refusal_is_402_and_charges_nothing(app, orch):
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=0.001)
    r = _chat(_client(app, run), max_tokens=4096)
    assert r.status_code == 402 and r.json()["error"]["type"] == "budget_exhausted"
    assert run.budget.spent == 0


def test_missing_usage_charges_worst_case(orch):
    from tests.conftest import FakeLLM
    upstream = httpx.Client(transport=httpx.MockTransport(FakeLLM(usage=False)), base_url="http://u")
    app = create_app(orch, upstream)
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=1.0)
    assert _chat(_client(app, run), max_tokens=100).status_code == 200
    rows = _rows(run)
    assert all(x["usage_missing"] for x in rows)
    assert rows[1]["units"] == 100  # charged the full output cap


def test_upstream_error_releases_hold(orch):
    upstream = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(500, json={"e": 1})),
                            base_url="http://u")
    app = create_app(orch, upstream)
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=1.0)
    assert _chat(_client(app, run)).status_code == 500
    assert run.budget.spent == 0 and run.budget.reserved == 0


def test_upstream_402_is_not_reported_as_our_budget(orch):
    upstream = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(402, json={})),
                            base_url="http://u")
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=1.0)
    assert _chat(_client(create_app(orch, upstream), run)).status_code == 502


def test_verify_metered_and_gated(app, orch, prices):
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=1.0)
    c = _client(app, run)
    bad = c.post("/env/verify", json={"config": {"fsync": "off"}, "tier": "M", "fidelity_s": 30})
    assert bad.status_code == 422 and run.budget.spent == 0
    ok = c.post("/env/verify", json={"config": {"shared_buffers": "512MB"}, "tier": "M", "fidelity_s": 30})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["results"]["S1"]["E_dev"] > 0
    row = _rows(run)[-1]
    assert row["kind"] == "verify" and row["unit"] == "machine_s" and row["fidelity_s"] == 30
    assert row["usd"] == pytest.approx(body["usd_charged"]) == pytest.approx(run.budget.spent)
    v = json.loads((run.dir / "verify.jsonl").read_text().splitlines()[0])
    assert v["config_hash"] == row["config_hash"]


def test_submit_queues_hidden_eval_and_hides_result(app, orch):
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=1.0)
    r = _client(app, run).post("/env/submit", json={"config": {"shared_buffers": "512MB"}, "tier": "M"})
    assert r.status_code == 200 and set(r.json()) == {"incumbent_id", "accepted", "gate_violations"}
    orch.hidden.drain(run.run_id)
    inc = json.loads((run.dir / "incumbents.jsonl").read_text().splitlines()[0])
    assert inc["hidden"] == "done" and inc["E_mean"] > 0 and inc["q"] is None  # uncalibrated
    assert inc["cost_at_submit"] == 0


def test_env_and_meta_scoped_by_run_kind(app, orch):
    task_run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=1.0)
    imp = orch.create_improver_run("adas", ["PG-01"], 1.0)
    assert _client(app, task_run).get("/meta/budget").status_code == 403
    assert _client(app, imp).get("/env/task").status_code == 403
    assert TestClient(app).get("/env/task").status_code == 401


def test_task_view_hides_references(app, orch):
    run = orch.create_task_run("adas", CODE, "PG-01", budget_usd=1.0)
    view = _client(app, run).get("/env/task").json()
    assert "reference" not in view["task"] and "action_space" in view["task"]
    assert view["prices"]["verify_usd_per_machine_second"]["M"] > 0
