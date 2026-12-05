# ADAS port: provenance and changes

Derived from **ADAS: Automated Design of Agentic Systems** (Hu, Lu, Clune),
https://github.com/ShengranHu/ADAS at commit `2702bee8fefda42255efc5be9f60e3bd3db96ae4` (2025-01-27),
files `_mgsm/search.py` and `_mgsm/mgsm_prompt.py`. Licensed Apache-2.0 (see `LICENSE`, copied unchanged).

## What maps to what

| ADAS | AllocBench |
|---|---|
| Agent = `forward(self, taskInfo)` answering one question | Tuning loop = `forward(self, taskInfo, env)` tuning one Postgres task under a $ budget |
| Meta agent (`search()`) proposes agents | Improver (`search.py`) proposes tuning loops: one RSI generation = one improver run |
| `evaluate_forward_fn`: exec candidate in-process on 128 questions | `Meta.evaluate`: harness runs the candidate in its own sandboxed task run on each train task, charged to `meta` |
| Fitness = bootstrap CI of accuracy | Fitness = mean anytime efficiency A over train tasks (fallback while uncalibrated: final hidden E / default-config E); see `harness/fitness.py` |
| Initial archive: CoT, Self-Consistency, Debate, ... | Seed tuners: propose-verify-refine (B4-like), screen-then-confirm, analyst-then-propose (`tuner_archive.py`) |

## Changes to ported code

- LLM client points at the AllocBench metering gateway (`harness.client.Harness.openai()`); no provider keys in the loop.
- Model, `max_tokens`, temperature and JSON mode come from run args, not hard-coded `gpt-*`.
  Temperature and `response_format` are off by default (current Claude models reject sampling params natively;
  behavior through OpenAI-compatible upstreams is unverified). JSON is parsed from text instead.
- Every LLM call carries an `X-Purpose` header (reported only, never scored).
- `BudgetExhausted` (HTTP 402) is re-raised everywhere ADAS caught bare `Exception`; backoff retries only 429/5xx/connection errors.
- `LLMAgentBase.query` only swallows malformed-output errors (ValueError/AssertionError/KeyError/TypeError);
  API errors propagate, so a loop cannot spin forever on free refused calls.
- `LLMAgentBase.query` returns outputs in `output_fields` order (ADAS returned model key order).
- Candidates are statically checked (AST only, nothing executed) before any paid evaluation.
- Each debug retry is a paid evaluation; default `debug_max` lowered from 3 to 1.
- The output of an improver run is loop_{g+1} = best archived candidate, reported via `/meta/result`.
- Meta prompt rewritten for the tuning-loop design problem; reflexion prompts kept with minimal edits.
