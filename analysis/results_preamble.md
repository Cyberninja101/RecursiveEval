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
