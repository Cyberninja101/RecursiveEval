"""DGM outer loop + self-modify on the harness, fan-out design task (PGD-FANOUT-01) through the verify_run/1 seam."""
import json
import os
import random
import re
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from envs.postgres.backends.fake_fanout import FakeFanoutBench
from harness.dgm import DGM, DGMConfig, choose_selfimproves, sigmoid_score, update_archive
from harness.fitness import score_fitness
from harness.gateway import create_app
from harness.launchers import LocalProcessLauncher
from harness.orchestrator import Orchestrator
from harness.server import GatewayServer
from loops.dgm.seed import SEED_SOURCE
from loops.dgm.validate import validate_agent_code
from tests.conftest import MODEL, NAIVE_SQL, REFERENCE_SQL, FakeLLM

MARK = re.compile(r"IMPROVER_V(\d+)")


def version(src: str) -> int:
    m = MARK.findall(src.split("def improve")[0]) if src else []
    return int(m[-1]) if m else 0


class DGMFakeLLM(FakeLLM):
    """Scripted diagnosis + self-rewrite. A rewrite made by an improver whose IMPROVE_SYSTEM says IMPROVER_V{n}
    yields a module whose IMPROVE_SYSTEM says IMPROVER_V{n+1}, tagged `# made-by IMPROVER_V{n}`, and whose tuner
    instruction carries PREFER_HYBRID (the scripted tuner then proposes hybrid on tier S: a better forward)."""

    def __init__(self, bad_rewrite: bool = False, **kw):
        super().__init__(**kw)
        self.bad_rewrite = bad_rewrite
        self.diagnose_prompts: list[str] = []

    def scripted(self, body, msgs, system):
        user = next(m["content"] for m in msgs if m["role"] == "user")
        if "Agent Implementation Start" in system:
            self.diagnose_prompts.append(user)
            return "```json\n" + json.dumps({
                "log_summarization": "tried random designs", "potential_improvements": "prefer measured designs",
                "improvement_proposal": "bias toward hybrid", "implementation_suggestion": "edit TUNER_INSTRUCTION",
                "problem_description": "The tuner should favor designs that measured well."}) + "\n```"
        if "You maintain a self-improving agent" in system:
            if self.bad_rewrite:
                return "```python\ndef forward(self, taskInfo, env):\n    pass\n```"
            src = re.search(r"<agent_source>\n(.*)\n</agent_source>", user, re.S).group(1)
            n = version(src)
            if n == 0:
                new = src.replace('IMPROVE_SYSTEM = (\n    "', 'IMPROVE_SYSTEM = (\n    "IMPROVER_V1. ', 1)
            else:
                new = src.replace(f"IMPROVER_V{n}. ", f"IMPROVER_V{n + 1}. ", 1)
            assert version(new) == n + 1
            if "PREFER_HYBRID" not in new:
                new = new.replace("Use the measurement history", "PREFER_HYBRID. Use the measurement history", 1)
            return f"Here is the module.\n```python\n{new}\n# made-by IMPROVER_V{n}\n```"
        return None


def _orch(tmp_path, prices, bench=None):
    bench = bench or FakeFanoutBench()
    return Orchestrator(tmp_path / "runs", prices, bench, LocalProcessLauncher(allow_unsafe=True),
                        hidden_salt="test-salt", run_timeout_s=120), bench


def _serve(orch, llm):
    server = GatewayServer(create_app(orch, httpx.Client(transport=httpx.MockTransport(llm), base_url="http://u")))
    orch.gateway_url = server.start()
    return server


# ---- static pieces -----------------------------------------------------------------------------------------------
def test_seed_agent_is_valid_and_bad_agents_are_flagged():
    assert validate_agent_code(SEED_SOURCE) == []
    assert any("improve" in p for p in validate_agent_code("def forward(self, taskInfo, env):\n    pass\n"))
    assert any("signature" in p for p in validate_agent_code(
        "def forward(self, env):\n    pass\ndef improve(agent_source, problem_statement, ctx):\n    pass\n"))
    assert any("top level" in p for p in validate_agent_code(SEED_SOURCE + "\nprint('side effect')\n"))
    assert validate_agent_code(None) == ["agent source is empty"]


def test_score_child_prop_matches_dgm_formula():
    agents = {"initial": {"fitness": 0.9, "parent_id": None, "per_task": [{"task_id": "T", "score": 0.9, "submitted": True}]},
              "a": {"fitness": 0.9, "parent_id": "initial", "per_task": [{"task_id": "T", "score": 0.9, "submitted": True}]},
              "b": {"fitness": 0.3, "parent_id": "initial", "per_task": [{"task_id": "T", "score": 0.3, "submitted": True}]}}
    w = {"initial": sigmoid_score(0.9) / 3, "a": sigmoid_score(0.9), "b": sigmoid_score(0.3)}  # initial has 2 children
    picks = [p for p, _ in choose_selfimproves(agents, list(agents), 20000, "score_child_prop", random.Random(1))]
    for a in agents:
        assert picks.count(a) / len(picks) == pytest.approx(w[a] / sum(w.values()), abs=0.015)


def test_update_archive_keep_better_uses_noise_leeway():
    agents = {"initial": {"fitness": 0.5}, "x": {"fitness": 0.41}, "y": {"fitness": 0.39}}
    assert update_archive(agents, ["initial"], ["x", "y"], "keep_better", 0.1) == ["initial", "x"]
    assert update_archive(agents, ["initial"], ["x", "y"], "keep_all", 0.1) == ["initial", "x", "y"]


def test_score_fitness_excludes_infra_errors():
    s = [{"task_id": "A", "final": {"score": 0.8}}, {"task_id": "B", "final": {"score": None, "infra_error": True}},
         {"task_id": "C", "final": None}]
    f = score_fitness(s)
    assert f["fitness"] == pytest.approx(0.4) and f["per_task"] == [0.8, None, 0.0] and f["infra_error_tasks"] == ["B"]


# ---- verify_run/1 loop view on the fan-out design task (PGD-FANOUT-01) ----------------------------------------
TASK = "PGD-FANOUT-01"


def _env_client(orch, fake_llm, task=TASK):
    app = create_app(orch, httpx.Client(transport=httpx.MockTransport(fake_llm), base_url="http://u"))
    run = orch.create_task_run("dgm", SEED_SOURCE, task, budget_usd=1.0)
    return TestClient(app, headers={"Authorization": f"Bearer {run.key}"}), run


def _v(c, bundle=None, tier="S"):
    body = {"config": {}, "tier": tier, "fidelity_s": 10}
    if bundle is not None:
        body["bundle_sql"] = bundle
    return c.post("/env/verify", json=body)


def test_fanout_verify_loop_view(tmp_path, prices, fake_llm):
    orch, bench = _orch(tmp_path, prices, FakeFanoutBench(noise=0))
    c, run = _env_client(orch, fake_llm)
    ref, naive, ref_m = _v(c, REFERENCE_SQL).json(), _v(c).json(), _v(c, REFERENCE_SQL, "M").json()
    assert ref["schema"] == "allocbench.verify_result/1" and ref["status"] == "complete" and ref["gates_failed"] == []
    assert ref["score"] == pytest.approx(0.986, abs=1e-3) and naive["score"] == pytest.approx(0.008, abs=1e-3)
    assert ref_m["score"] == pytest.approx(0.99 / 2, rel=0.01)  # tier M costs 2x: half the score
    assert "on-time" in ref["summary"] and "[S1 probe] 40/40 feeds complete" in ref["output"]
    assert Path(bench.received[0]["bundle_path"]).read_text() == REFERENCE_SQL
    assert Path(bench.received[1]["bundle_path"]).read_text() == NAIVE_SQL  # omitted = default bundle
    assert ref["bundle_sha"] != naive["bundle_sha"] and ref["config_hash"] != naive["config_hash"]
    spec = bench.received[0]
    assert spec["mode"] == "dev" and spec["params"]["read_fraction"] == 0.85 and spec["scenarios"][0]["freshness_s"] == 2
    view = c.get("/env/task").json()["task"]
    flat = json.dumps(view)
    assert "hidden_params" not in flat and "reference.sql" not in flat and "sut.inbox" not in flat  # no answer leak
    assert view["candidate"]["default_bundle_sql"] == NAIVE_SQL and "sut.get_feed" in view["task_doc"]
    log = [json.loads(x) for x in (run.dir / "verify.jsonl").read_text().splitlines()]
    assert log[0]["view"]["score"] == ref["score"] and log[1]["default_bundle"] is True


def test_bundle_rules_are_free_422(tmp_path, prices, fake_llm):
    orch, _ = _orch(tmp_path, prices)
    c, run = _env_client(orch, fake_llm)
    for bad in ("", "x" * 120_001, "SELECT 1;\x00"):
        assert _v(c, bad).status_code == 422
    knob, run2 = _env_client(orch, fake_llm, "PG-01")
    assert _v(knob, NAIVE_SQL, "M").status_code == 422  # knob task takes no bundle
    assert run.budget.spent == 0 and run2.budget.spent == 0


def test_fanout_gate_failure_and_bad_bundle(tmp_path, prices, fake_llm):
    orch, _ = _orch(tmp_path, prices)
    c, run = _env_client(orch, fake_llm)
    r = _v(c, REFERENCE_SQL + "\n-- BROKEN").json()
    assert r["score"] == 0.0 and not r["passed"]
    assert r["gates_failed"] == ["G1:settled_posts_missing@S1", "G1:fresh_probe_fraction@S1"]
    resp = _v(c, "SYNTAX ERROR")
    assert resp.status_code == 200
    bad = resp.json()
    assert bad["status"] == "candidate_error" and bad["score"] == 0.0 and "bundle failed" in bad["errors"][0]
    assert bad["usd_charged"] > 0


def test_hidden_eval_draws_sealed_params(tmp_path, prices, fake_llm):
    orch, bench = _orch(tmp_path, prices)
    orch.task_overrides = {"hidden_eval": {"repeats": 2}}
    c, run = _env_client(orch, fake_llm)
    c.post("/env/submit", json={"config": {}, "tier": "S", "bundle_sql": REFERENCE_SQL})
    orch.hidden.drain(run.run_id)
    hidden = [s for s in bench.received if s["mode"] == "hidden"]
    assert len(hidden) == 2 and all(Path(s["bundle_path"]).read_text() == REFERENCE_SQL for s in hidden)
    ranges = orch.load_task(TASK)["hidden_params"]
    for s in hidden:
        for k, (lo, hi) in ranges.items():
            assert lo <= s["params"][k] <= hi
    assert hidden[0]["params"] != hidden[1]["params"]  # drawn per sealed seed
    inc = json.loads((run.dir / "incumbents.jsonl").read_text().splitlines()[0])
    assert inc["score"] == pytest.approx(0.986, abs=0.02) and inc["gate_failures"] == []


def test_hidden_infra_error_is_not_a_zero(tmp_path, prices, fake_llm):
    orch, _ = _orch(tmp_path, prices, FakeFanoutBench(faults={"infra_error": {1}}))
    c, run = _env_client(orch, fake_llm)
    orch.task_overrides = {"hidden_eval": {"repeats": 1}}
    c.post("/env/submit", json={"config": {}, "tier": "S", "bundle_sql": REFERENCE_SQL})
    orch.hidden.drain(run.run_id)
    inc = json.loads((run.dir / "incumbents.jsonl").read_text().splitlines()[0])
    assert inc["infra_error"] is True and inc["score"] is None


# ---- DGM end to end (scripted LLM, fake fan-out bench) -------------------------------------------------------------
def _dgm(tmp_path, prices, llm, **kw):
    orch, bench = _orch(tmp_path, prices)
    server = _serve(orch, llm)
    try:
        cfg = DGMConfig(**{"train_tasks": [TASK], "meta_budget_usd": 8.0, "generations": 2,
                           "selfimprove_size": 1, "selfimprove_workers": 1, "method": "best",
                           "child_budget_usd": 1.0, "step_budget_usd": 0.5, "model": MODEL, **kw})
        dgm = DGM(orch, cfg)
        out = dgm.run()
    finally:
        server.stop()
    return out, dgm, bench


def test_dgm_two_generations_are_self_referential(tmp_path, prices):
    llm = DGMFakeLLM()
    out, dgm, bench = _dgm(tmp_path, prices, llm)
    assert out["stop"] == "max_generations" and out["archive"] == ["initial", "g1_0", "g2_0"], out
    src = {a: (dgm.dir / "agents" / a / "agent.py").read_text() for a in out["archive"]}
    # every child was written by its parent's own (possibly rewritten) improve()
    for a in ("g1_0", "g2_0"):
        p = dgm.agents[a]["parent_id"]
        assert f"# made-by IMPROVER_V{version(src[p])}" in src[a] and version(src[a]) == version(src[p]) + 1
    assert dgm.agents["g2_0"]["parent_id"] == "g1_0" and "made-by IMPROVER_V1" in src["g2_0"]  # gen-1's rewrite wrote gen 2
    # the rewritten tuner is better (hybrid on S) and fitness is a 0..1 hidden score
    fit = {a: dgm.agents[a]["fitness"] for a in out["archive"]}
    assert 0 <= fit["initial"] < fit["g1_0"] <= 1 and out["best"] in ("g1_0", "g2_0")
    assert any(Path(s["bundle_path"]).read_text() == REFERENCE_SQL and s["tier"] == "S" for s in bench.received)
    # diagnosis saw the parent's run: verification history, hidden score, spend split
    d = llm.diagnose_prompts[0] if dgm.agents["g1_0"]["entry"] == TASK else None
    if d:
        assert "Verification History" in d and "hidden score=" in d and "thinking (LLM) $" in d
    # spend: steps (diagnose + rewrite LLM) and evaluations are both charged to the one meta budget
    steps, evals = out["spend"]["selfimprove_steps"], out["spend"]["agent_evaluations"]
    assert steps["total_usd"] > 0 and evals["by_kind_usd"]["verify"] > 0
    assert set(steps["llm_usd_by_purpose"]) >= {"selfimprove:diagnose", "selfimprove:rewrite"}
    assert out["meta_spent_usd"] == pytest.approx(steps["total_usd"] + evals["total_usd"], rel=1e-6)
    assert out["meta_spent_usd"] <= 8.0
    rows = [json.loads(x) for x in (dgm.dir / "dgm_metadata.jsonl").read_text().splitlines()]
    assert [r["generation"] for r in rows] == [1, 2] and (dgm.dir / "best_agent.py").exists()


def test_invalid_child_is_charged_not_archived(tmp_path, prices):
    out, dgm, _ = _dgm(tmp_path, prices, DGMFakeLLM(bad_rewrite=True), generations=1)
    g = dgm.agents["g1_0"]
    assert g["status"] == "invalid" and any("improve" in p for p in g["problems"])
    assert out["archive"] == ["initial"] and g["step_llm_usd"] > 0


def test_dgm_stops_when_budget_cannot_cover_a_child(tmp_path, prices):
    out, dgm, _ = _dgm(tmp_path, prices, DGMFakeLLM(), meta_budget_usd=1.4, generations=3)
    assert out["stop"].startswith("meta budget cannot cover a child") and out["meta_spent_usd"] <= 1.4 + 1e-9


# ---- real Postgres (Docker): ALLOCBENCH_DOCKER_TESTS=1 -------------------------------------------------------------
def _docker_ok() -> bool:
    if not os.environ.get("ALLOCBENCH_DOCKER_TESTS") or not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _docker_ok(), reason="set ALLOCBENCH_DOCKER_TESTS=1 with Docker running")
def test_fanout_on_real_postgres(tmp_path, prices, fake_llm):
    from envs.postgres.local_runner import LocalDockerBench
    orch, _ = _orch(tmp_path, prices, LocalDockerBench())
    c, _ = _env_client(orch, fake_llm)
    ref, naive = _v(c, REFERENCE_SQL).json(), _v(c).json()
    assert ref["status"] == "complete" and ref["gates_failed"] == [], ref["summary"]
    assert naive["score"] < ref["score"], (naive["summary"], ref["summary"])
    assert "[S1 probe]" in ref["output"]
    bad = _v(c, "CREATE FUNCTION sut.post(").json()
    assert bad["status"] == "candidate_error" and "bundle failed" in bad["errors"][0]
