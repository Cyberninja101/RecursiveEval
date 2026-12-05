import json
from pathlib import Path

import pytest

from envs.postgres import local_runner
from harness import REPO_ROOT
from harness import cli


def test_named_trial_resolves_fixture_and_skips_gateway(monkeypatch, tmp_path, capsys):
    specs = []

    class Bench:
        def run(self, spec):
            specs.append(spec)
            return {"ok": True, "status": "ok", "scenarios": {"S1": {"slo_met": False}}}

    monkeypatch.setattr(local_runner, "LocalDockerBench", Bench)
    monkeypatch.setattr(cli, "build", lambda args: pytest.fail("verification started a model gateway"))
    output = tmp_path / "reports/trial.json"
    status = cli.main(["verify", "--task", "PGD-TENANT-01", "--candidate", "reference",
                       "--variant", "flood", "--seed", "23", "--output", str(output)])
    assert status == 0
    (spec,) = specs
    assert spec["seed"] == 23
    assert spec["params"]["noisy_mode"] == "flood"
    assert Path(spec["policy_path"]).name == "reference.py"
    report = json.loads(capsys.readouterr().out)
    assert report == json.loads(output.read_text())
    assert report["meta"]["variant"] == "flood"
    assert report["scenarios"]["S1"]["slo_met"] is False


def test_demo_exports_only_values_from_recorded_trials(tmp_path):
    output = tmp_path / "demo.json"
    assert cli.main(["export-demo", "--output", str(output)]) == 0
    demo = json.loads(output.read_text())
    assert demo["schema"] == "recursiveeval.recorded_demo/1"
    assert {task["id"] for task in demo["tasks"]} == {"PGD-FANOUT-01", "PGD-TENANT-01"}
    for task in demo["tasks"]:
        for workload in task["workloads"]:
            assert any(row["candidate"] == task["baseline"] for row in workload["trials"])
            for row in workload["trials"]:
                record = json.loads((REPO_ROOT / row["source"]).read_text())
                assert record["meta"]["seed"] == workload["seed"]
                assert record["meta"]["candidate"] == row["candidate"]
                assert row["p99_ms"] == record["scenarios"]["S1"]["p99_ms"]
                assert row["goodput_tps"] == record["scenarios"]["S1"]["good_tps"]
