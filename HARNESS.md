# Harness v0: how it runs

```
orchestrator (harness/orchestrator.py)  one run = (loop, task, regime, seed); improver run = one RSI generation
 ├─ gateway (harness/gateway.py)         the ONLY door from a loop to LLMs and the environment
 │    POST /v1/chat/completions          OpenAI-compatible proxy → upstream (e.g. Vercel AI Gateway)
 │    /env/task /env/verify /env/submit /env/budget      task runs only
 │    /meta/evaluate /meta/result /meta/budget            improver runs only
 ├─ loop process (launcher: local | modal)   sees only ALLOCBENCH_GATEWAY_URL + ALLOCBENCH_RUN_KEY
 ├─ bench containers (backend: fake | docker | modal)   Postgres 17 + pgbench, one per verification
 └─ hidden evaluator                     sealed seeds, harness-paid, results never returned to loops
```

## Metering (the "hooks")
No hooks live in loop code: an RSI loop rewrites its own source, so in-loop meters could be edited away.
Everything is measured at the gateway / env API:

| Ledger `kind` | Charged when | Units |
|---|---|---|
| `read` | every LLM call: uncached + cached input tokens | tokens |
| `think` | every LLM call: output (incl. reasoning) tokens | tokens |
| `verify` | every `env.verify`: machine-seconds incl. start-up and warm-up, priced at tier+loadgen × `prod_scale` × regime | machine_s |

`phase` (`task` | `meta`) comes from the harness-issued run key, never from the loop. README's `meta` bucket =
all rows with `phase == meta` (improver LLM calls + every candidate's train-task runs).

Hard budget: each charge is **reserved at its worst case before it runs** (input bytes as tokens + `max_tokens`;
verify timeout seconds) and settled at the actual cost. Child runs chain to the improver's meta budget.
Refusal = HTTP 402. The gateway refuses rather than under-meters: `stream=true`, unpriced models, missing output cap.
Missing `usage` in an upstream response is charged at the worst case.

Optional `X-Purpose` header on LLM calls → `llm_usd_by_purpose` (reported only, never scored).

## Outputs (`runs/<loop>/<task>/<regime>/seed<k>/`)
`ledger.jsonl`, `verify.jsonl`, `incumbents.jsonl` (harness-only), `summary.json`, `loop.log`, `loop_code.py`, `run.json`.
Improver runs: `runs/<loop>/improver/<regime>/seed<k>/` with `archive.jsonl`, `candidates/<k>/<task>/...`, `result_loop.py`.

## Run
```bash
uv sync --extra dev            # + --extra modal for Modal
uv run pytest -q               # fake LLM + fake bench, no network

export ALLOCBENCH_UPSTREAM_BASE_URL=https://ai-gateway.vercel.sh/v1
export ALLOCBENCH_UPSTREAM_API_KEY=...       # AI Gateway key
export ALLOCBENCH_HIDDEN_SALT=...            # secret
uv run allocbench run-task --task PG-01 --design propose_verify_refine --bench docker --launcher local --unsafe-local-loop
uv run allocbench improve --train PG-01,PG-02 --meta-budget 20 --n-candidates 3 --bench docker --launcher local --unsafe-local-loop
# Modal (after `modal setup` and creating Secret "allocbench"):
modal run harness/modal_app.py::run_task --task PG-01
```
`--launcher local` runs LLM-written code on your machine with no isolation; use it only with trusted/scripted models.

## Defaults picked (change freely)
- Improver fitness = mean anytime A on train tasks (hidden-eval based); uncalibrated fallback = final hidden E / stock-config E.
- Improver and `phase=meta` runs refuse non-`split: train` tasks.
- Verify price = (tier + loadgen container) × `prod_scale` × regime; every verify starts a fresh Postgres (start-up is charged).
- Holds are worst case, so a loop stops with some budget unspent once the next worst-case hold doesn't fit.
- ADAS: temperature + JSON mode off, `max_tokens` 4096 (tuners) / 8192 (meta), `debug_max` 1; child-run budget = task card budget unless `child_budget_usd`.
- Docker backend serializes benches (one host); hidden eval cap 20 per run, 3 × 180 s repeats per scenario (README).

## Status
| Piece | State |
|---|---|
| ledger, budgets, gateway, env API, hidden-eval queue, summaries, ADAS port | tested with fake LLM + fake bench |
| `bench_runner.py` + Dockerfile (real Postgres/pgbench) | written, **not run** (no Docker daemon) |
| Modal bench/loop backends, `modal_app.py` | written, **not run** (no Modal account) |
| Task numbers (rates, caps, budgets, scale, refs) | **placeholders** (`calibrated: false`) |
| Machine prices | Modal Sandbox list price (fetched 2026-12-05); LLM prices for 3 Claude models only |
| Scenario S3, workload W3, PG-03/05/06, checkpoint hidden evals, RSI α/N metrics | not yet |
