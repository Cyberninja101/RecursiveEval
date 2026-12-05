## Where things stand (17:50 EST)

| task | state | result so far |
|---|---|---|
| PGD-FANOUT-01 | **done** (2 generations, 34 min, $0.70 of $3 meta) | Seed agent **0.499** hidden score (q 0.493). Gen 1 child crashed on its own code (0). Gen 2 child measured a 0.977 tier-S candidate during its run but **never submitted** it (0). Best stays the seed: no RSI gain. |
| PG-01 (knob, provisional 3rd) | **running** (seed agent evaluating; restarted 17:43 after a rate-limit crash) | Seed's first verifies already hit **score 1.0** on tier S (100% on-time, p99 9 ms vs 50 ms cap). The task saturates: no headroom for RSI to show. |
| PGD-TENANT-01 | **blocked: not measurable on this laptop yet** | Calibrated, but the **reference policy fails the 0.99 quiet-tenant gate** on S/M/L, so every candidate would score 0. Diagnosis below. DGM run not started. |
| Ablations (verify / meta × current/plus/heavy) | not started | Code merged (peer session's `--verify-mode` / `--meta-mode`, with lazy per-trial holds). Waiting on baselines. |

### What the FANOUT run shows

- The sealed hidden eval caught a regression that self-reports would have hidden. The gen-2 child's best dev
  measurement was 0.977, about 2× the seed's 0.499. Its rewritten submit logic never called `env.submit`, so its
  hidden score is 0 and the archive kept the seed. This is the clearest evidence so far that the eval is needed.
- Self-modification is brittle at this model size: 2 of 2 children regressed (one runtime crash, one silent
  no-submit). Both passed the static code check.
- Compute split: the seed spent **78% of its evaluation $ on verification** and 22% on LLM tokens. Half its verify
  runs were invalid configs (`candidate_error`), so the ledger shows the waste.
- Not yet shown: an RSI improvement the eval detects, or any statistical confidence (n = 1 run, 1 sealed seed).

### TENANT gate vs this laptop's noise floor

Worst quiet-tenant compliance (gate needs ≥ 0.99), tier S.

| workload | policy | this laptop | Ronald's machine |
|---|---|---|---|
| our sealed draw (heavy, noisy tenant 3, 33 rps, 30 s) | reference | 0.979 (fails) | not run |
| our sealed draw | FCFS (default) | 0.950 (fails) | not run |
| Ronald's heavy, seed 11 | reference | 0.969 (fails) | 0.993 (passes) |
| Ronald's heavy, seed 11 | FCFS | not run | fails (overall on-time 0.86) |

- Lateness is uniform across all tenants (including the noisy one) and all ops. p50 is 2 ms on both machines, but
  cheap-op p99 is **40–200 ms here vs 5–10 ms on Ronald's**. That's host/VM jitter, not scheduling: macOS Spotlight
  (`mds_stores`, ~80% CPU) and StorageManagementService (~50–135%) were busy, load average 5–8.
- A repeat battery is running (reference vs FCFS × 3, at 30 s and at 10 s, the seed's verify length). Decision: if
  reference passes once the host is quiet, run TENANT unchanged; if reference and FCFS separate cleanly, use a
  documented local-only gate between them; otherwise TENANT is Modal-only.

### Infra issues hit (fixed)

- **Vercel caps `alibaba/qwen4-35b-a3b` at 5 requests/min per account.** A 429 crashed PG-01's seed agent (bogus
  0.0), so that run was discarded and restarted. Fix: a host-wide per-model limiter + 429 Retry-After waits in the
  trusted gateway (`harness/ratelimit.py`, `ALLOCBENCH_UPSTREAM_RPM=5`). Consequence: one DGM run is ~150–200 LLM
  calls, at least ~35 min of LLM time alone. The 12-run ablation grid is LLM-bound at ~6+ h unless the limit is
  raised or another model is used.
- Parallel runs no longer share CPUs during a trial: `LocalDockerBench` takes a host-wide flock.
