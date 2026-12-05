"""allocbench CLI: start the gateway, run a loop on a task, or run an RSI generation.

Upstream LLM provider (OpenAI-compatible) from env:
  ALLOCBENCH_UPSTREAM_BASE_URL  e.g. https://ai-gateway.vercel.sh/v1 (Vercel AI Gateway)
  ALLOCBENCH_UPSTREAM_API_KEY   e.g. your AI_GATEWAY_API_KEY
  ALLOCBENCH_HIDDEN_SALT        secret salt for sealed hidden-eval seeds
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from envs.postgres.backends import get_bench_backend
from harness import REPO_ROOT
from harness.gateway import create_app, make_upstream
from harness.launchers import get_launcher
from harness.orchestrator import Orchestrator
from harness.prices import DEFAULT_SHEET, PriceSheet
from harness.server import GatewayServer


def build(args) -> tuple[Orchestrator, GatewayServer]:
    prices = PriceSheet.load(args.prices, args.regime)
    bench = get_bench_backend(args.bench)
    launcher = get_launcher(args.launcher, **({"allow_unsafe": args.unsafe_local_loop} if args.launcher == "local" else {}))
    salt = os.environ.get("ALLOCBENCH_HIDDEN_SALT")
    if not salt:
        print("warning: ALLOCBENCH_HIDDEN_SALT unset; using a dev salt (hidden seeds are NOT sealed)", file=sys.stderr)
        salt = "dev-salt"
    orch = Orchestrator(Path(args.runs), prices, bench, launcher, hidden_salt=salt,
                        run_timeout_s=args.run_timeout_s)
    base, key = os.environ.get("ALLOCBENCH_UPSTREAM_BASE_URL"), os.environ.get("ALLOCBENCH_UPSTREAM_API_KEY")
    if not base or not key:
        sys.exit("set ALLOCBENCH_UPSTREAM_BASE_URL and ALLOCBENCH_UPSTREAM_API_KEY")
    server = GatewayServer(create_app(orch, make_upstream(base, key)), host=args.host, port=args.port)
    orch.gateway_url = args.public_url or server.start()
    if args.public_url:
        server.start()
    return orch, server


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="allocbench")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--regime", default="R1")
        p.add_argument("--prices", default=str(DEFAULT_SHEET))
        p.add_argument("--runs", default=str(REPO_ROOT / "runs"))
        p.add_argument("--bench", choices=["fake", "docker", "modal"], default="fake")
        p.add_argument("--launcher", choices=["local", "modal"], default="local")
        p.add_argument("--unsafe-local-loop", action="store_true",
                       help="allow the local launcher (no isolation: LLM-written code runs on this machine)")
        p.add_argument("--model", default="anthropic/claude-opus-5-5")
        p.add_argument("--host", default="127.0.0.1")
        p.add_argument("--port", type=int, default=0)
        p.add_argument("--public-url", default=None, help="gateway URL reachable from loop sandboxes")
        p.add_argument("--run-timeout-s", type=float, default=4 * 3600)
        p.add_argument("--seed", type=int, default=0)

    p = sub.add_parser("run-task", help="run one tuning loop on one task")
    common(p)
    p.add_argument("--loop", default="adas")
    p.add_argument("--design", default="propose_verify_refine", help="seed design name, or a path to a .py file")
    p.add_argument("--task", required=True)
    p.add_argument("--budget", type=float, default=None)

    p = sub.add_parser("improve", help="one RSI generation: improver run on train tasks")
    common(p)
    p.add_argument("--loop", default="adas")
    p.add_argument("--train", default="PG-01,PG-02")
    p.add_argument("--meta-budget", type=float, required=True)
    p.add_argument("--n-candidates", type=int, default=5)
    p.add_argument("--meta-model", default=None)
    p.add_argument("--no-initial-eval", action="store_true")

    args = ap.parse_args(argv)
    orch, server = build(args)
    try:
        if args.cmd == "run-task":
            from loops.adas.tuner_archive import DESIGNS
            code = Path(args.design).read_text() if args.design.endswith(".py") else DESIGNS[args.design]["code"]
            out = orch.run_task(args.loop, code, args.task, seed=args.seed, budget_usd=args.budget,
                                args={"model": args.model})
        else:
            out = orch.run_improver(args.loop, args.train.split(","), args.meta_budget, seed=args.seed, args={
                "model": args.model, "meta_model": args.meta_model, "n_candidates": args.n_candidates,
                "evaluate_initial": not args.no_initial_eval, "child_args": {"model": args.model}})
        print(json.dumps(out, indent=2, default=str))
    finally:
        server.stop()


if __name__ == "__main__":
    main()
