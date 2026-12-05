# RecursiveEval — DGM (RSI) results, local Docker (CPU)

_Updated 2026-12-05 17:39 EST. Regenerated per DGM generation by `python -m analysis.dgm_results`._

**Setup.** DGM self-improvement loop (`harness.cli dgm`), one run per task, local Docker on the laptop CPU
(Postgres, verifier and, for TENANT, the proxy each in their own resource-capped container). Model
`alibaba/qwen4-35b-a3b` via Vercel AI Gateway (`--max-tokens 12000 --reasoning-max-tokens 2000`). Meta budget $3.00,
2 generations, 1 self-improve per generation, $0.50 per child evaluation, $0.50 per self-modify step. `--smoke` hidden
protocol: 30 s × 1 sealed seed, at most 3 hidden evals per run. Not a benchmark result.

**Tasks.** `origin/zenny-ron` has two design tasks, PGD-FANOUT-01 (SQL bundle) and PGD-TENANT-01 (scheduling policy).
PG-01 (knob tuning) is a provisional 3rd until the team confirms which task was meant.

**Columns.** *hidden score* = the DGM fitness: the 0..1 normalized SLO efficiency of the agent's final submission on the
sealed run, 0 if any gate fails. *q* = (E − E_default) / (E_ref − E_default) from the calibration file. Knob tasks have
no reference, so their q is blank. *gate values* = the verifier's gate checks on the last hidden eval: fanout
freshness/validity, tenant worst quiet-tenant compliance (needs ≥ 0.99). *think $ / verify $* = the agent's spend on LLM
tokens and on verification runs during that evaluation.

**Caveats.**
- Uncalibrated cards (dev placeholders). The sealed seed draws TENANT `noisy_mode=heavy` (the dev mode), so the hidden
  eval does not test flood or burst.
- FANOUT ran before the host-wide trial lock existed, so a few of its trials overlapped another job. Later runs
  serialize every trial across processes, so each measurement has the CPUs to itself.
- One run per task, so differences between generations are within run-to-run noise until we have repeats.

## PGD-FANOUT-01

- run dir: `/Users/jzhou/Documents/RecursiveEval/runs/fanout_qwen/dgm/improver/R1/seed0`
- model `alibaba/qwen4-35b-a3b`, generations 2, self-improve/gen 1, meta budget $3.0, per-task child budget $0.5, step budget $0.5
- calibration (same hidden protocol): E_default 251453, E_ref 22749558 (ref tier S); hidden protocol {'duration_s': 30, 'repeats': 1, 'aggregate': 'median', 'max_per_run': 3}
- state: finished — max_generations, meta spent $0.698

| gen | agent | parent | diagnosed on | status | hidden score (fitness) | q | final tier | gate values (last hidden eval) | think $ | verify $ | LLM calls | verifies | submits | notes |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 0 | initial | – | – | evaluated | 0.499 | 0.493 | M | feed_items_invalid=0, settled_posts_missing=0, fresh_probe_fraction=1.0, error_rate=0.0 | 0.0792 | 0.2946 | 45 | 15 | 6 | budget exhausted |
| 1 | g1_0 | initial | PGD-FANOUT-01 | failed_eval | 0.000 | – | – | – | 0.0016 | 0.0000 | 1 | 0 | 0 | crashed: AttributeError: 'Info' object has no attribute 'field'. Did you mean: '_fields'? |
| 2 | g2_0 | initial | PGD-FANOUT-01 | evaluated | 0.000 | – | – | – | 0.0864 | 0.2264 | 53 | 12 | 0 | never submitted (scored 0) |

Best-so-far by generation: gen 0: initial (0.499) → gen 1: initial (0.499) → gen 2: initial (0.499)

| gen | parent ← entry | children | compiled | archive | meta $ spent (cum.) |
|---|---|---|---|---|---|
| 1 | initial ← PGD-FANOUT-01 | g1_0 | none | initial | 0.380 |
| 2 | initial ← PGD-FANOUT-01 | g2_0 | g2_0 | initial, g2_0 | 0.698 |

## PGD-TENANT-01

_not started (no DGM run under `/Users/jzhou/Documents/RecursiveEval/runs/tenant_qwen`)_

## PG-01

_not started (no DGM run under `/Users/jzhou/Documents/RecursiveEval/runs/pg01_qwen`)_

