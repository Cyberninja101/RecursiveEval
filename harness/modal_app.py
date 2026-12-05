"""Run AllocBench on Modal. UNTESTED: written before a Modal account was linked.

    modal run harness/modal_app.py::run_task --task PG-01 --design propose_verify_refine
    modal run harness/modal_app.py::improve --train PG-01,PG-02 --meta-budget 20

Layout: the orchestrator + gateway run in one Modal Function; the gateway is exposed with
`modal.forward` (documented as experimental) so loop sandboxes can reach it. Loop sandboxes may
only talk to that host; bench sandboxes have no network. Runs persist to Volume "allocbench-runs".

Needs Modal Secret "allocbench" with ALLOCBENCH_UPSTREAM_BASE_URL, ALLOCBENCH_UPSTREAM_API_KEY,
ALLOCBENCH_HIDDEN_SALT.
"""
from __future__ import annotations

import modal

PORT = 8000
DEFAULT_MODEL = "anthropic/claude-opus-5-5"

app = modal.App("allocbench")
runs_volume = modal.Volume.from_name("allocbench-runs", create_if_missing=True)
image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("fastapi", "uvicorn", "httpx", "pyyaml", "openai", "backoff", "modal")
    .env({"PYTHONPATH": "/root/allocbench"})
    .add_local_dir("harness", "/root/allocbench/harness")
    .add_local_dir("envs", "/root/allocbench/envs")
    .add_local_dir("loops", "/root/allocbench/loops")
    .add_local_dir("tasks", "/root/allocbench/tasks")
    .add_local_dir("prices", "/root/allocbench/prices")
)


def _serve_and_run(regime: str, fn):
    import os
    from pathlib import Path

    from envs.postgres.backends.modal_backend import ModalBench
    from harness.gateway import create_app, make_upstream
    from harness.launchers import ModalLoopLauncher
    from harness.orchestrator import Orchestrator
    from harness.prices import PriceSheet
    from harness.server import GatewayServer

    orch = Orchestrator(Path("/runs"), PriceSheet.load(regime=regime), ModalBench(), ModalLoopLauncher(),
                        hidden_salt=os.environ["ALLOCBENCH_HIDDEN_SALT"])
    upstream = make_upstream(os.environ["ALLOCBENCH_UPSTREAM_BASE_URL"], os.environ["ALLOCBENCH_UPSTREAM_API_KEY"])
    server = GatewayServer(create_app(orch, upstream), host="0.0.0.0", port=PORT)
    with modal.forward(PORT) as tunnel:
        server.start()
        orch.gateway_url = tunnel.url
        try:
            return fn(orch)
        finally:
            server.stop()
            runs_volume.commit()


@app.function(image=image, secrets=[modal.Secret.from_name("allocbench")], volumes={"/runs": runs_volume},
              timeout=24 * 3600)
def run_task(task: str = "PG-01", design: str = "propose_verify_refine", seed: int = 0, regime: str = "R1",
             budget: float | None = None, model: str = DEFAULT_MODEL) -> dict:
    from loops.adas.tuner_archive import DESIGNS

    return _serve_and_run(regime, lambda orch: orch.run_task(
        "adas", DESIGNS[design]["code"], task, seed=seed, budget_usd=budget, args={"model": model}))


@app.function(image=image, secrets=[modal.Secret.from_name("allocbench")], volumes={"/runs": runs_volume},
              timeout=24 * 3600)
def improve(train: str = "PG-01,PG-02", meta_budget: float = 20.0, n_candidates: int = 5, seed: int = 0,
            regime: str = "R1", model: str = DEFAULT_MODEL, child_budget: float | None = None) -> dict:
    return _serve_and_run(regime, lambda orch: orch.run_improver(
        "adas", train.split(","), meta_budget, seed=seed,
        args={"model": model, "n_candidates": n_candidates, "child_budget_usd": child_budget,
              "child_args": {"model": model}}))
