"""Metering gateway: the only door from a loop to LLMs and to the environment.

- POST /v1/chat/completions   OpenAI-compatible proxy -> upstream (e.g. Vercel AI Gateway).
  Reserve worst case -> forward -> settle actual from `usage` -> ledger rows (read, think).
  Refuses (never under-meters): stream=true, unpriced model, no output cap.
- /env/*   task card, metered verify, submit, budget   (task runs only)
- /meta/*  evaluate candidate loops, declare result    (improver runs only)
- /run/info

Budget refusals are HTTP 402 (not 429, so client retry/backoff logic does not spin on them).
"""
from __future__ import annotations

import json
import time

import httpx
from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, Response

from harness.env_service import GateError
from harness.ledger import BudgetExhausted, new_id
from harness.orchestrator import Orchestrator, RunClosed, RunState
from harness.prices import UnpricedModel
from harness.ratelimit import limiter_from_env, post_limited

PER_MESSAGE_OVERHEAD_TOKENS = 8
REQUEST_OVERHEAD_TOKENS = 64
# Request fields the gateway knows how to meter. Anything else is refused (could change cost unseen).
ALLOWED_FIELDS = {
    "model", "messages", "max_tokens", "max_completion_tokens", "n", "stream", "temperature", "top_p", "stop",
    "seed", "response_format", "tools", "tool_choice", "parallel_tool_calls", "presence_penalty",
    "frequency_penalty", "logit_bias", "user", "reasoning_effort",
    "reasoning",  # Vercel: {"max_tokens": N} caps reasoning (counted inside completion_tokens, so max_tokens bounds it)
}


def oai_error(status: int, message: str, type_: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": type_, "code": type_}}, status_code=status)


def worst_case_input_tokens(body: dict) -> int:
    """Upper bound without a tokenizer: one token per UTF-8 byte of everything that becomes input."""
    payload = {k: body.get(k) for k in ("messages", "tools", "response_format", "tool_choice") if k in body}
    n_bytes = len(json.dumps(payload, ensure_ascii=False).encode())
    return n_bytes + PER_MESSAGE_OVERHEAD_TOKENS * len(body.get("messages") or []) + REQUEST_OVERHEAD_TOKENS


def create_app(orch: Orchestrator, upstream: httpx.Client) -> FastAPI:
    app = FastAPI(title="allocbench-gateway")
    prices = orch.prices
    limiter = limiter_from_env()

    @app.exception_handler(RunClosed)
    def run_closed(request, exc):
        return oai_error(409, "run is closed; no new charges accepted", "run_closed")

    def auth(authorization: str | None = Header(None)) -> RunState:
        key = (authorization or "").removeprefix("Bearer ").strip()
        run = orch.run_for_key(key)
        if run is None:
            raise HTTPException(401, "unknown run key")
        return run

    def task_run(run: RunState = Depends(auth)) -> RunState:
        if run.kind != "task":
            raise HTTPException(403, "env API is only available to task runs")
        return run

    def improver_run(run: RunState = Depends(auth)) -> RunState:
        if run.kind != "improver":
            raise HTTPException(403, "meta API is only available to improver runs")
        return run

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    # ---- LLM --------------------------------------------------------------
    @app.post("/v1/chat/completions")
    def chat_completions(body: dict = Body(...), run: RunState = Depends(auth),
                         x_purpose: str | None = Header(None)):
        with run.track():
            return _chat(body, run, x_purpose)

    def _chat(body: dict, run: RunState, x_purpose: str | None):
        unknown = sorted(set(body) - ALLOWED_FIELDS)
        if unknown:
            return oai_error(400, f"fields not supported by the metering gateway: {unknown}", "invalid_request_error")
        if body.get("stream"):
            return oai_error(400, "stream=true is not supported by the metering gateway (v0)", "invalid_request_error")
        model = body.get("model", "")
        try:
            price = prices.llm_price(model)
        except UnpricedModel as e:
            return oai_error(400, str(e), "unpriced_model")
        max_out = body.get("max_completion_tokens") or body.get("max_tokens")
        if not max_out:
            return oai_error(400, "set max_tokens or max_completion_tokens: the gateway needs an output cap "
                                  "to reserve the worst-case cost", "invalid_request_error")
        rs = body.get("reasoning")
        if rs is not None and not (isinstance(rs, dict) and set(rs) <= {"max_tokens", "effort", "enabled", "exclude"}
                                   and int(rs.get("max_tokens") or 0) < int(max_out)):
            return oai_error(400, "reasoning must be an object {max_tokens < max_tokens, effort, enabled, exclude}",
                             "invalid_request_error")
        n = int(body.get("n") or 1)
        est_in = worst_case_input_tokens(body)
        hold_read = est_in * price.input / 1e6
        hold_think = n * int(max_out) * price.output / 1e6
        try:
            res = run.budget.reserve(hold_read + hold_think)
        except BudgetExhausted as e:
            return oai_error(402, str(e), "budget_exhausted")
        call_id, t0 = new_id("llm"), time.time()
        try:  # provider RPM caps are waited out here (host-wide), never surfaced to the loop as errors
            r, rate_wait_s = post_limited(upstream, body, limiter)
        except httpx.HTTPError as e:
            res.release()
            return oai_error(502, f"upstream error: {type(e).__name__}: {e}", "upstream_error")
        if r.status_code != 200:
            res.release()
            if r.status_code == 402:  # upstream credit problem must not look like OUR budget refusal
                return oai_error(502, f"upstream returned 402: {r.text[:500]}", "upstream_payment_required")
            return Response(r.content, status_code=r.status_code,
                            media_type=r.headers.get("content-type", "application/json"))
        data = r.json()
        usage = data.get("usage") or {}
        missing = not ("prompt_tokens" in usage and "completion_tokens" in usage)
        if missing:  # never under-meter: charge the reserved worst case
            in_tok, cached, out_tok, reasoning = est_in, 0, n * int(max_out), None
            read_usd, think_usd = hold_read, hold_think
        else:
            in_tok, out_tok = int(usage["prompt_tokens"]), int(usage["completion_tokens"])
            cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
            read_usd, think_usd = prices.llm_cost(model, in_tok, cached, out_tok)
        overrun = res.settle(read_usd + think_usd)
        common = {"call_id": call_id, "model": model, "purpose": x_purpose,
                  "latency_s": time.time() - t0 - rate_wait_s, "usage_missing": missing,
                  **({"rate_wait_s": round(rate_wait_s, 2)} if rate_wait_s else {})}
        if overrun > 0:
            common["overrun_usd"] = overrun
        run.ledger.append("read", read_usd, in_tok, "tokens", cached_tokens=cached, **common)
        pc = (data.get("usage") or {}).get("cost")  # provider-billed $ (Vercel), for reconciliation only
        run.ledger.append("think", think_usd, out_tok, "tokens", reasoning_tokens=reasoning,
                          **({"provider_cost_usd": float(pc)} if isinstance(pc, (int, float)) else {}), **common)
        return data

    # ---- run ----------------------------------------------------------------
    @app.get("/run/info")
    def run_info(run: RunState = Depends(auth)):
        out = {"run_id": run.run_id, "kind": run.kind, "phase": run.phase, "loop": run.loop,
               "seed": run.seed, "args": run.args}
        if run.kind == "task":
            out["loop_code"] = run.loop_code
            out["task_id"] = run.task["id"]
        return out

    # ---- env ----------------------------------------------------------------
    def _env_call(run: RunState, fn):
        try:
            with run.track():
                return fn()
        except BudgetExhausted as e:
            return oai_error(402, str(e), "budget_exhausted")
        except GateError as e:
            raise HTTPException(422, e.violations)

    @app.get("/env/task")
    def env_task(run: RunState = Depends(task_run)):
        return run.env.task_view()

    @app.post("/env/verify")
    def env_verify(body: dict = Body(...), run: RunState = Depends(task_run)):
        return _env_call(run, lambda: run.env.verify(body.get("config") or {}, body.get("tier", ""),
                                                     body.get("scenarios"), int(body.get("fidelity_s", 30)),
                                                     body.get("edits"), body.get("bundle_sql"),
                                                     body.get("policy_py")))

    @app.post("/env/submit")
    def env_submit(body: dict = Body(...), run: RunState = Depends(task_run)):
        return _env_call(run, lambda: run.env.submit(body.get("config") or {}, body.get("tier", ""),
                                                     body.get("edits"), body.get("bundle_sql"),
                                                     body.get("policy_py")))

    @app.get("/env/budget")
    def env_budget(run: RunState = Depends(task_run)):
        return {**run.budget.snapshot(), "spent_by_kind_usd": dict(run.ledger.totals)}

    # ---- meta ----------------------------------------------------------------
    @app.post("/meta/evaluate")
    def meta_evaluate(body: dict = Body(...), run: RunState = Depends(improver_run)):
        with run.track():
            return {"job_id": orch.meta_evaluate(run, body["code"], body.get("name", ""))}

    @app.get("/meta/evaluate/{job_id}")
    def meta_job(job_id: str, run: RunState = Depends(improver_run)):
        job = run.meta_jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "unknown job")
        return job

    @app.get("/meta/budget")
    def meta_budget(run: RunState = Depends(improver_run)):
        return run.budget.snapshot()

    @app.post("/meta/result")
    def meta_result(body: dict = Body(...), run: RunState = Depends(improver_run)):
        run.result = {"code": body.get("code"), "name": body.get("name", ""), "fitness": body.get("fitness"),
                      "chosen_by": "improver",
                      **{k: body[k] for k in ("diagnosis", "problem_statement", "error") if k in body}}
        return {"ok": True}

    return app


def make_upstream(base_url: str, api_key: str, timeout_s: float = 600) -> httpx.Client:
    return httpx.Client(base_url=base_url.rstrip("/"), headers={"Authorization": f"Bearer {api_key}"},
                        timeout=timeout_s)
