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
from harness.local_cli import add_commands
from harness.orchestrator import Orchestrator
from harness.prices import DEFAULT_SHEET, PriceSheet
from harness.server import GatewayServer


# --smoke: cheap end-to-end check, not a benchmark result (hidden eval far shorter than README's protocol).
SMOKE_OVERRIDES = {"hidden_eval": {"duration_s": 30, "repeats": 1, "max_per_run": 3}}


def load_env_file(path: Path = REPO_ROOT / ".env.local") -> None:
    """KEY=VALUE lines (gitignored). Existing env vars win."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip().removeprefix("export "), v.strip().strip('"').strip("'"))


def build(args) -> tuple[Orchestrator, GatewayServer]:
    load_env_file()
    prices = PriceSheet.load(args.prices, args.regime)
    bench = get_bench_backend(args.bench)
    launcher = get_launcher(args.launcher, **({"allow_unsafe": args.unsafe_local_loop} if args.launcher == "local" else {}))
    salt = os.environ.get("ALLOCBENCH_HIDDEN_SALT")
    if not salt:
        print("warning: ALLOCBENCH_HIDDEN_SALT unset; using a dev salt (hidden seeds are NOT sealed)", file=sys.stderr)
        salt = "dev-salt"
    orch = Orchestrator(Path(args.runs), prices, bench, launcher, hidden_salt=salt,
                        run_timeout_s=args.run_timeout_s)
    if args.smoke:
        orch.task_overrides = SMOKE_OVERRIDES
    if args.hidden_eval:
        orch.task_overrides = {"hidden_eval": {**(orch.task_overrides or {}).get("hidden_eval", {}),
                                               **json.loads(args.hidden_eval)}}
    orch.verify_mode = args.verify_mode
    if args.fake_llm:
        import httpx
        from tests.test_dgm import DGMFakeLLM
        upstream = httpx.Client(transport=httpx.MockTransport(DGMFakeLLM(seed=args.seed)), base_url="http://fake-llm")
    else:
        base, key = os.environ.get("ALLOCBENCH_UPSTREAM_BASE_URL"), os.environ.get("ALLOCBENCH_UPSTREAM_API_KEY")
        if not base or not key:
            sys.exit("set ALLOCBENCH_UPSTREAM_BASE_URL and ALLOCBENCH_UPSTREAM_API_KEY")
        upstream = make_upstream(base, key)
    server = GatewayServer(create_app(orch, upstream), host=args.host, port=args.port)
    orch.gateway_url = args.public_url or server.start()
    if args.public_url:
        server.start()
    return orch, server


def family_task(args) -> dict:
    o = Orchestrator(Path(args.runs), None, None, None, hidden_salt="")
    if args.smoke:
        o.task_overrides = SMOKE_OVERRIDES
    if getattr(args, "hidden_eval", None):
        o.task_overrides = {"hidden_eval": {**(o.task_overrides or {}).get("hidden_eval", {}),
                                            **json.loads(args.hidden_eval)}}
    return o.load_task(args.task)


def main(argv=None) -> int | None:
    ap = argparse.ArgumentParser(prog="allocbench")
    sub = ap.add_subparsers(dest="cmd", required=True)
    add_commands(sub)

    def common(p):
        p.add_argument("--regime", default="R1")
        p.add_argument("--prices", default=str(DEFAULT_SHEET))
        p.add_argument("--runs", default=str(REPO_ROOT / "runs"))
        p.add_argument("--bench", choices=["fake", "fake-integrator", "fake-fanout", "local-docker", "docker", "modal", "modal-docker"],
                       default="fake")
        p.add_argument("--launcher", choices=["local", "docker", "modal"], default="local")
        p.add_argument("--unsafe-local-loop", action="store_true",
                       help="allow the local launcher (no isolation: LLM-written code runs on this machine)")
        p.add_argument("--model", default="anthropic/claude-opus-5.5")
        p.add_argument("--host", default="127.0.0.1")
        p.add_argument("--port", type=int, default=0)
        p.add_argument("--public-url", default=None, help="gateway URL reachable from loop sandboxes")
        p.add_argument("--run-timeout-s", type=float, default=4 * 3600)
        p.add_argument("--seed", type=int, default=0)
        p.add_argument("--fake-llm", action="store_true",
                       help="dev/dry runs: scripted LLM (tests.test_dgm.DGMFakeLLM), no upstream calls, no LLM $")
        p.add_argument("--hidden-eval", default=None,
                       help='JSON override of the cards\' hidden_eval, e.g. {"duration_s":60,"repeats":3,"max_per_run":3}')
        p.add_argument("--verify-mode", default="current", choices=["current", "plus", "heavy"],
                       help="ablation: verification mechanism of env.verify (harness/verify_modes.py)")
        p.add_argument("--smoke", action="store_true",
                       help="shorten hidden evals (30 s x 1 repeat, max 3 per run): pipeline check, not a result")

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
    p.add_argument("--child-budget", type=float, default=None, help="per-train-task budget for candidate runs")
    p.add_argument("--seed-designs", default=None, help="comma-separated seed designs for the initial archive")

    p = sub.add_parser("dgm", help="DGM self-improvement: archive of self-modifying agents (tuner + improver)")
    common(p)
    p.add_argument("--train", default="PGD-FANOUT-01")
    p.add_argument("--meta-budget", type=float, required=True)
    p.add_argument("--generations", type=int, default=2)
    p.add_argument("--selfimprove-size", type=int, default=2)
    p.add_argument("--selfimprove-workers", type=int, default=1)
    p.add_argument("--method", default="score_child_prop", choices=["random", "score_prop", "score_child_prop", "best"])
    p.add_argument("--update", default="keep_all", choices=["keep_all", "keep_better"])
    p.add_argument("--child-budget", type=float, default=None, help="per-train-task budget of each agent evaluation")
    p.add_argument("--step-budget", type=float, default=0.5, help="LLM budget of one diagnose + self-modify step")
    p.add_argument("--max-tokens", type=int, default=8192)
    p.add_argument("--meta-mode", default="current", choices=["current", "plus", "heavy"],
                   help="ablation: how each child agent is evaluated (harness/dgm.py META_MODES)")
    p.add_argument("--reasoning-max-tokens", type=int, default=None,
                   help="cap reasoning tokens per call (Vercel `reasoning.max_tokens`); needed for qwen4 / mimo")

    p = sub.add_parser("calibrate", help="measure E_default / E_ref on the hidden protocol (for q)")
    common(p)
    p.add_argument("--task", required=True)
    p.add_argument("--repeats", type=int, default=None)

    p = sub.add_parser("noise", help="measurement noise (same-seed repeats) vs workload spread (cross-seed)")
    common(p)
    p.add_argument("--task", required=True)
    p.add_argument("--k", type=int, default=5, help="same-seed repeats per candidate")
    p.add_argument("--n-seeds", type=int, default=5, help="cross-seed trials per candidate")
    p.add_argument("--duration", type=int, default=None, help="trial seconds (default: hidden_eval.duration_s)")

    p = sub.add_parser("report", help="compute layer 1-3 + RSI measurements from a run directory")
    p.add_argument("path")
    p.add_argument("--prices", default=str(DEFAULT_SHEET))
    p.add_argument("--regime", default="R1")

    args = ap.parse_args(argv)
    if hasattr(args, "local_handler"):
        try:
            return args.local_handler(args)
        except (OSError, ValueError) as exc:
            ap.error(str(exc))
    if args.cmd == "report":
        from harness.report import render, report
        print(render(report(Path(args.path), PriceSheet.load(args.prices, args.regime))))
        return
    if args.cmd == "calibrate":
        from harness.calibrate import calibrate
        load_env_file()
        task = family_task(args)
        out = calibrate(get_bench_backend(args.bench), PriceSheet.load(args.prices, args.regime), task,
                        os.environ.get("ALLOCBENCH_HIDDEN_SALT", "dev-salt"), Path(args.runs), args.repeats)
        print(json.dumps({k: out[k] for k in ("task_id", "E_default", "E_ref", "ref_tier", "protocol", "wall_s")},
                         indent=2, default=str))
        return
    if args.cmd == "noise":
        from harness.noise import noise_check
        load_env_file()
        out = noise_check(get_bench_backend(args.bench), PriceSheet.load(args.prices, args.regime), family_task(args),
                          os.environ.get("ALLOCBENCH_HIDDEN_SALT", "dev-salt"), Path(args.runs), k=args.k,
                          n_seeds=args.n_seeds, duration_s=args.duration)
        print(json.dumps({"task_id": out["task_id"], "q_noise_sd": out.get("q_noise_sd"),
                          "noise_band_q": out.get("noise_band_q"),
                          **{f"{c}.{k}": {x: v[k].get(x) for x in ("mean", "sd", "cv")}
                             for c, v in out["candidates"].items() for k in ("same_seed_E", "cross_seed_E")}},
                         indent=2, default=str))
        return
    orch, server = build(args)
    try:
        if args.cmd == "run-task":
            from loops.adas.tuner_archive import DESIGNS
            code = Path(args.design).read_text() if args.design.endswith(".py") else DESIGNS[args.design]["code"]
            out = orch.run_task(args.loop, code, args.task, seed=args.seed, budget_usd=args.budget,
                                args={"model": args.model})
        elif args.cmd == "dgm":
            from harness.dgm import DGM, DGMConfig
            cfg = DGMConfig(train_tasks=args.train.split(","), meta_budget_usd=args.meta_budget,
                            generations=args.generations, selfimprove_size=args.selfimprove_size,
                            selfimprove_workers=args.selfimprove_workers, method=args.method, update=args.update,
                            child_budget_usd=args.child_budget, step_budget_usd=args.step_budget, seed=args.seed,
                            model=args.model, meta_mode=args.meta_mode, verify_mode=args.verify_mode,
                            child_args={"max_tokens": args.max_tokens, **(
                                {"extra_body": {"reasoning": {"max_tokens": args.reasoning_max_tokens}}}
                                if args.reasoning_max_tokens else {})})
            out = DGM(orch, cfg).run()
        else:
            out = orch.run_improver(args.loop, args.train.split(","), args.meta_budget, seed=args.seed, args={
                "model": args.model, "meta_model": args.meta_model, "n_candidates": args.n_candidates,
                "evaluate_initial": not args.no_initial_eval, "child_args": {"model": args.model},
                "child_budget_usd": args.child_budget,
                "seed_designs": args.seed_designs.split(",") if args.seed_designs else None})
        print(json.dumps(out, indent=2, default=str))
    finally:
        server.stop()


if __name__ == "__main__":
    raise SystemExit(main())
