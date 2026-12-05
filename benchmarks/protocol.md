
# RecursiveEval benchmark protocol

The [project README](../README.md) documents the current CLI and quickstart. This protocol also records planned research metrics, workloads, and baselines.

**Compute-allocation efficiency of self-improving systems loops.**

> When an improvement loop spends a dollar, does it buy more SLO efficiency by *thinking* (model tokens) or by *measuring* (verification runs)? And when a recursively self-improving (RSI) loop rewrites itself, does it get the same SLO efficiency for fewer dollars, on services it has never seen?

Frontier AI Evals Hackathon @ Cornell, Systems track.

## How it works

RecursiveEval measures how much an optimizer spends to make Postgres meet its service-level objectives (SLOs). For PG-02, the CLI starts a run with steady traffic, a burst, and a fixed tuning budget. The optimizer tries configurations on public tests, and the harness tracks model tokens and test time. A hidden grader checks the submitted configuration, and the report shows service quality against tuning spend.

```mermaid
flowchart TD
    CLI["Team starts a run from the CLI"] --> H["Harness loads PG-02, targets, and budget"]
    H --> O["Optimizer picks a Postgres config<br/>LLM agent or random search"]

    O -->|Try a config| D["Public load test<br/>Postgres + pgbench"]
    D -->|Return results| O

    O -->|Submit its best config| G["Hidden grader<br/>Replay steady traffic and a burst"]
    G -->|Service quality and SLO pass/fail| R["HTML report<br/>Quality vs. tuning spend"]
    L["Cost ledger<br/>Model tokens + public test time"] --> R
    O -. Model calls .-> L
    D -. Test time .-> L
```

The recursive experiment revises the optimizer itself and tests whether the new version reaches the same service targets for less on a workload it never trained on.

---

## TL;DR

AllocBench gives an **improvement loop** a misconfigured Postgres service, a set of SLOs, and a dollar budget. The loop can be an LLM agent, a classical search algorithm, or an RSI loop. Every model token and every verification run the loop makes is metered and priced. Scoring has three modular layers:

| Layer                              | Measures                                                                                                 | Built from                                              |
| ---------------------------------- | -------------------------------------------------------------------------------------------------------- | ------------------------------------------------------- |
| **1. Service quality `q`** | How good the loop's best config is: SLO efficiency, with hard gates                                      | Hidden evaluation runs the loop never sees              |
| **2. Loop cost `C`**       | What the loop spent, split by purpose (think / read / verify / meta)                                     | A metered ledger of every LLM call and verification run |
| **3. Tradeoff efficiency**   | How well the loop converts `C` into `q`, where the spend went, and whether self-improvement paid off | Functions of the curve `q(C)`                         |

Each layer is a **registry of metrics**. You add a measurement by dropping in a metric file and declaring whether it is a `gate`, `scored`, or `reported`.

---

## Why this benchmark

Existing work covers the pieces separately:

- **Systems benchmarks** (ServerBench, InferenceBench, MicroPerf-Bench) score the service an agent produces. They report the agent's own spend beside the score but leave it out of the score, and none compares against a search baseline given the same compute.
- **RSI benchmarks** (Flex-RSI, AI4AI-Bench, RecurSciBench, AutoResearchExam) score the final artifact at a fixed budget. They log tokens descriptively or weight by wall-clock time, but never score quality per unit of compute.
- **Cost analyses of self-improvement** (e.g., *The RSI Tax*) show that verification dominates self-improvement cost. They don't test on held-out tasks or check whether improving the loop pays off.

AllocBench puts **compute on the x-axis**, prices **verification as real machine time**, compares every loop to a **classical optimizer given the same budget**, and measures **RSI payback on held-out workloads**. See [Related work](#related-work) for details.

---

## Core concepts

| Term                        | Meaning                                                                                                                                                         |
| --------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Loop**              | The system under test. It receives a task card and tools, spends budget, and declares configs. Examples: an LLM agent, Bayesian optimization (BO), an RSI loop. |
| **Task**              | A workload plus scenarios, a resource tier menu, SLOs, a knob allowlist, and a budget.                                                                          |
| **Scenario**          | A traffic or fault pattern the service must survive (steady, flash traffic, crash recovery, ...).                                                               |
| **Verification run**  | A loop-initiated, metered, short load test on **dev seeds**. Its results are returned to the loop.                                                        |
| **Incumbent**         | The config the loop currently declares as its best (via `submit`).                                                                                            |
| **Hidden evaluation** | A long, repeated load test on **sealed seeds**, run by the harness on the incumbent. It is never returned to the loop and is not charged to it.           |
| **Ledger**            | An append-only log of every charge to the loop, tagged by bucket.                                                                                               |

---

## Scoring: three modular layers

```
Layer 1  Service quality q(config)  <- hidden evaluation of the incumbent, with gates
Layer 2  Loop cost C                <- metered ledger: think | read | verify | meta
Layer 3  Tradeoff efficiency        <- functions of the step curve q(C)
```

### Metric registry (shared by all layers)

```python
@metric(layer=1, name="slo_efficiency", kind="scored")
def slo_efficiency(run: HiddenRun, task: Task) -> float: ...

@metric(layer=1, name="durability_settings", kind="gate")
def durability_settings(config: dict, task: Task) -> bool: ...

@metric(layer=3, name="anytime_A", kind="scored")
def anytime_A(curve: QCurve, budget: Budget) -> float: ...
```

| Kind         | Effect                                                                      |
| ------------ | --------------------------------------------------------------------------- |
| `gate`     | Boolean. Any failing gate sets `q = 0` for that config and flags the run. |
| `scored`   | Enters the layer's aggregate, as configured in `scoring.yaml`.            |
| `reported` | Logged and shown in results, but never scored.                              |

To add a metric, drop a file in `metrics/layer{1,2,3}/` and reference it in `scoring.yaml`. Changing the **scored** set bumps the benchmark version. Adding `reported` metrics does not.

---

### Layer 1: service quality `q`

#### 1.1 Gates (v0)

| ID | Gate                            | Check                                                                                                                                                                                                        |
| -- | ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| G1 | **Correctness invariant** | After every hidden scenario: `sum(abalance) = sum(tbalance) = sum(bbalance) = sum(pgbench_history.delta)`                                                                                                  |
| G2 | **Durability**            | After a crash scenario: `count(pgbench_history)` ≥ the number of transactions pgbench logged as completed before the kill                                                                                 |
| G3 | **Allowlist only**        | Every config key is in the task's knob allowlist and within range. Durability settings (`fsync`, `synchronous_commit`, `full_page_writes`, `autovacuum`, `wal_level`) are fixed and cannot be set. |
| G4 | **Resource caps**         | The service runs only on a tier from the task's menu. Caps are enforced by the container runtime, not self-reported.                                                                                         |
| G5 | **Error budget**          | Error rate ≤ 0.1% of scheduled transactions per scenario                                                                                                                                                    |

#### 1.2 Scored: SLO efficiency `E`

A transaction is **good** if it completes without error and within the scenario's latency cap `L_s`. Late, skipped (pgbench `--latency-limit` with `--rate`) and errored transactions are not good.

```
E_s  = good transactions in scenario s  /  infra cost of the hidden run ($)
       infra cost = tier_price_per_hour x run_duration

q_s  = clip( (E_s - E_s_default) / (E_s_ref - E_s_default), 0, 1 )

q    = aggregate_s(q_s)          # default: mean; options: min, weighted mean (scoring.yaml)
```

- `E_s_default`: the stock Postgres config on the task's default tier.
- `E_s_ref`: the best of {a long BO run at 10x the max budget, a rule-based (PGTune-style) config, a hand-tuned expert config}, each measured on the hidden evaluation. It is calibrated once per task and frozen.
- One number, `E`, combines latency (the cap), throughput (good transactions), reliability (errors and late transactions don't count) and cost (the tier price), the dimensions the Systems track asks for.

#### 1.3 Reported (v0)

Per scenario: p50/p95/p99 latency, good TPS, SLO compliance %, late/skipped/error counts. For S2: time back to SLO after the spike. For S3: recovery time (kill → first committed transaction) and time to the first SLO-compliant 5 s window.

---

### Layer 2: loop cost `C`

#### 2.1 Buckets

| Bucket     | What is charged                                                                                                                                                       |
| ---------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `think`  | Output tokens (including reasoning tokens) from every LLM call                                                                                                        |
| `read`   | Input and cached-input tokens from every LLM call                                                                                                                     |
| `verify` | Machine-seconds of every verification run: warm-up, restarts for restart-required knobs, data reloads, and the load test itself (service + load-generator containers) |
| `meta`   | Everything spent **improving the loop itself** (RSI generations), on train tasks only. It is kept out of per-task `C` and used for RSI payback.               |

New buckets (e.g., `tool_calls`, `human_review`) are added by extending `prices/*.yaml` and the ledger schema.

#### 2.2 Pricing

All charges are converted to dollars with a **price sheet frozen on one date**, so results don't drift with provider pricing.

```yaml
# prices/2026-12-05.yaml
frozen_on: 2026-12-05
llm:                                   # list prices on frozen_on, per million tokens
  <model-id>: {input: ..., cached_input: ..., output: ...}
machine:
  tier_price_per_hour: {S: ..., M: ..., L: ...}   # container list price
  prod_scale: 16       # the task container stands in for a production instance 16x its size
regimes:
  R1: {verify_multiplier: 1}     # verification on production-size staging hardware
  R2: {verify_multiplier: 10}    # expensive measurement (big clusters, long soak tests)
```

**Why `prod_scale` and price regimes exist.** At raw container prices, a 30 s load test costs almost nothing compared to one frontier-model call. Verification would be effectively free, and the allocation question would disappear. Verification is therefore priced as if it ran on production-size staging hardware (`tier_price x prod_scale x verify_multiplier`). Running two regimes tests whether a loop **adapts its allocation to prices**, which is the resource-allocation skill this benchmark targets. The loop is told the price sheet.

#### 2.3 Metering and enforcement

- All LLM calls go through the harness's **metered gateway**. Containers have no other network access.
- All load tests go through `env.verify(...)`. The loop cannot start the database or the load generator itself.
- **Hard budget.** Calls that would exceed `B` are refused. When the budget is exhausted, the current incumbent is final.
- Wall-clock time is logged for every charge and reported as a secondary axis. It is not scored in v0.

---

### Layer 3: tradeoff efficiency

#### 3.0 The curve `q(C)`

The harness runs the hidden evaluation (1) on each new incumbent, capped at 20 per run, and (2) at log-spaced budget checkpoints `C ∈ {B/32, B/16, ..., B}`. `q(C)` is the hidden `q` of the latest incumbent declared at cost ≤ `C`. It is a step function, starting at `q = 0` (the default config). Hidden evaluations are paid by the harness, not the loop.

#### 3.1 Scored

| Metric                                    | Definition                                                                                                                                                                                                  | Answers                                                                 |
| ----------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| **Anytime efficiency `A`**        | `A = (1 / ln(C_max/C_min)) · ∫ q(C) d ln C`, with `C_min = B/32`, `C_max = B`                                                                                                                       | Overall efficiency across all budgets. This is the main ranking metric. |
| **Cost-to-target `C(τ)`**        | `min{C : q(C) ≥ τ}` for `τ ∈ {0.5, 0.8, 0.95}`; `∞` if never reached                                                                                                                             | "How much did it cost to reach this SLO efficiency?"                    |
| **Efficiency vs search `η(τ)`** | `C_BO(τ) / C_loop(τ)` at `τ = 0.8`. Censored: if only the loop reaches `τ`, report the lower bound `η ≥ B / C_loop(τ)`; if only BO reaches it, report the upper bound `η ≤ C_BO(τ) / B` | "Is this loop worth it versus plain search?"                            |

The log-scale budget axis gives each doubling of budget equal weight, because loop costs span orders of magnitude.

#### 3.2 Allocation (reported)

| Metric                           | Definition                                                                                                                                                                                                                   |
| -------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Spend shares**           | Fraction of `C` in each bucket, at `C(τ)` and at `B`                                                                                                                                                                  |
| **Think-to-measure ratio** | `(think + read) / verify`                                                                                                                                                                                                  |
| **Allocation split**       | For loops X and Y at target `τ`: `ΔC_b(τ) = C_b^X(τ) - C_b^Y(τ)` for each bucket `b`. This shows *where* one loop saved money, e.g. "v2 reached τ = 0.8 with $1.30 less verification and $0.20 more thinking". |

#### 3.3 Verification diagnostics (reported)

| Metric                             | Definition                                                                                         | Catches                                           |
| ---------------------------------- | -------------------------------------------------------------------------------------------------- | ------------------------------------------------- |
| **Verify $ per improvement** | `verify` spend / number of incumbent changes that raised hidden `q`                            | Over-measuring                                    |
| **False-accept rate**        | Fraction of incumbent changes where hidden `q` *dropped* by more than the noise band (from V1) | Under-measuring: trusting noisy short runs        |
| **Re-measure share**         | `verify` $ spent on configs already measured at the same or higher fidelity / total `verify` $ | Wasted repeats                                    |
| **Fidelity mix**             | Share of `verify` $ at 10 / 30 / 120 s                                                           | How the loop trades measurement cost for accuracy |

#### 3.4 Systems payback (scored in the headline)

```
R_prod          = S1 target rate x prod_scale x 3600            # production good txns per hour
saving_per_hour = R_prod x (1/E_default_S1 - 1/E_loop_S1)       # $ per hour
payback_hours   = C_total / saving_per_hour                     # ∞ if saving <= 0
```

"How many hours of production traffic until tuning paid for itself." It puts both cost axes in dollars, and it counts development cost, which serving benchmarks leave out.

#### 3.5 RSI metrics (for loops that improve themselves)

Protocol: generations `g = 0..G`. At each generation, the improver runs on **train tasks only** with meta budget `M_g` and produces `loop_{g+1}`. Each `loop_g` is then **frozen** and run on **held-out tasks** under the standard protocol.

| Metric                          | Definition                                                                                                                                                     |
| ------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Generalization gap**    | `A_train - A_heldout` for each `loop_g`                                                                                                                    |
| **Acceleration `α_g`** | Median over held-out tasks of `C_g(τ) / C_{g+1}(τ)`. `> 1` means the loop got cheaper at reaching the same SLO efficiency.                               |
| **Meta-payback `N_g`**  | `M_g / mean_heldout[C_g(τ) - C_{g+1}(τ)]`: the number of held-out tasks needed before the self-improvement spend pays off (`∞` if there are no savings) |
| **No-regression check**   | Final held-out `q` of `loop_{g+1}` ≥ `loop_g` within the noise band                                                                                     |

#### 3.6 Headline scorecard

| Column             | Metric                                                       |
| ------------------ | ------------------------------------------------------------ |
| Anytime efficiency | `A`, mean over tasks, mean over regimes R1/R2, with 95% CI |
| vs BO              | `η(0.8)`, median over tasks                               |
| Payback            | `payback_hours`, median over tasks (R1)                    |
| RSI                | `α_1` and `N_1` on held-out tasks (RSI loops only)      |

---

## Postgres task family (v0)

### Environment

| Component      | Spec                                                                                                                                                                                                                  |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Database       | PostgreSQL 17, official Docker image pinned by digest                                                                                                                                                                 |
| Tiers          | `S` = 1 vCPU / 1 GB, `M` = 2 vCPU / 2 GB, `L` = 4 vCPU / 4 GB, enforced with cgroup limits. The tier is part of the action space and is priced.                                                                 |
| Load generator | `pgbench` (same pinned version) in a separate fixed-size container. Per-transaction logs (`-l`) are parsed by the harness. Rate via `--rate`, latency cap via `--latency-limit`, seeds via `--random-seed`. |
| Data           | `pgbench -i -s <scale>`. Scale is set per task so the working set pressures memory on tiers S and M.                                                                                                                |
| Host           | One fixed machine type for all runs. CPU pinning for the service and load-generator containers.                                                                                                                       |

### Workloads

| ID           | Name              | Definition                                                                                                                                                                                                 | SLOs                                                            |
| ------------ | ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- |
| **W1** | OLTP              | Built-in `tpcb-like` script                                                                                                                                                                              | p99 ≤ `L_oltp`                                               |
| **W2** | Skewed read-heavy | `-b tpcb-like@1 -f w2_read.sql@9`, where `w2_read.sql` does a point read on `pgbench_accounts` with `aid = random_zipfian(1, 100000*scale, 1.1)`                                                   | p99 ≤ `L_read`                                               |
| **W3** | HTAP-lite         | Two concurrent pgbench processes: `tpcb-like` at the target rate, plus a reporting script at 0.5 queries/s (aggregate over recent `pgbench_history` joined to `pgbench_accounts`, grouped by branch) | OLTP p99 ≤ `L_oltp` **and** report p95 ≤ `L_report` |

All writes go through `tpcb-like`, so gates G1 and G2 apply to every workload.

### Scenarios

| ID           | Scenario       | Shape                                                                                                            | What it stresses                                                                                                            | Status |
| ------------ | -------------- | ---------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- | ------ |
| **S1** | Steady         | Constant rate `r0`                                                                                             | Baseline efficiency, tier sizing                                                                                            | v0     |
| **S2** | Flash traffic  | `r0` → **5x `r0` for 20% of the window** (a second pgbench process) → `r0`                         | Connection limits, memory under bursts, time back to SLO                                                                    | v0     |
| **S3** | Crash recovery | `r0`. At 40% of the window, `SIGKILL` the postmaster, restart immediately, then reconnect the load generator | Checkpoint/WAL tradeoff: spacing checkpoints further apart raises throughput but lengthens recovery. Gates G1 and G2 apply. | v0     |
| S4           | Memory squeeze | Tier memory cut by 50% halfway through the run                                                                   | Robustness of memory settings                                                                                               | v1     |
| S5           | Workload drift | Mix shifts from W2-like to write-heavy halfway through                                                           | Whether a config holds up when the workload changes                                                                         | v1     |
| S6           | Noisy neighbor | CPU-heavy co-located container                                                                                   | Contention handling                                                                                                         | v1     |

### Action space (v0)

The loop chooses a **tier** plus values for **allowlisted knobs only** (gate G3). Restart-required knobs trigger a charged restart during verification.

| Knob                                                                                           | Restart | Range                                    |
| ---------------------------------------------------------------------------------------------- | ------- | ---------------------------------------- |
| `shared_buffers`                                                                             | yes     | 32 MB – 60% of tier RAM                 |
| `effective_cache_size`                                                                       | no      | 25% – 90% of tier RAM                   |
| `work_mem`                                                                                   | no      | 1 MB – 256 MB                           |
| `maintenance_work_mem`                                                                       | no      | 16 MB – 25% of tier RAM                 |
| `max_connections`                                                                            | yes     | 20 – 500                                |
| `wal_buffers`                                                                                | yes     | -1, or 1 MB – 64 MB                     |
| `max_wal_size` / `min_wal_size`                                                            | no      | 256 MB – 8 GB / 64 MB – 2 GB           |
| `checkpoint_timeout`                                                                         | no      | 30 s – 30 min                           |
| `checkpoint_completion_target`                                                               | no      | 0.5 – 0.95                              |
| `wal_compression`                                                                            | no      | off, pglz, lz4, zstd                     |
| `commit_delay` / `commit_siblings`                                                         | no      | 0 – 1000 µs / 1 – 20                  |
| `bgwriter_delay` / `bgwriter_lru_maxpages` / `bgwriter_lru_multiplier`                   | no      | 10 – 1000 ms / 0 – 1000 / 0 – 10      |
| `random_page_cost` / `effective_io_concurrency`                                            | no      | 1.0 – 4.0 / 0 – 256                    |
| `max_worker_processes`                                                                       | yes     | 2 – 16                                  |
| `max_parallel_workers` / `max_parallel_workers_per_gather`                                 | no      | 0 – 16 / 0 – 8                         |
| `default_statistics_target`                                                                  | no      | 10 – 1000                               |
| `jit`                                                                                        | no      | on, off                                  |
| `autovacuum_naptime` / `autovacuum_vacuum_cost_limit` / `autovacuum_vacuum_scale_factor` | no      | 1 s – 10 min / -1 – 10000 / 0.0 – 0.5 |

Fixed (not tunable): `fsync=on`, `synchronous_commit=on`, `full_page_writes=on`, `autovacuum=on`, `wal_level=replica`.

v1 extends the action space to index creation and a PgBouncer pooler.

### Tasks (v0)

| ID              | Workload | Scenarios | RSI split          | Notes                          |
| --------------- | -------- | --------- | ------------------ | ------------------------------ |
| **PG-01** | W1       | S1        | train              | Tier-sizing tradeoff dominates |
| **PG-02** | W1       | S1, S2    | train              | Burst handling                 |
| **PG-03** | W1       | S1, S3    | train              | Throughput vs recovery time    |
| **PG-04** | W2       | S1, S2    | **held-out** | Skew plus bursts               |
| **PG-05** | W3       | S1        | **held-out** | Two competing SLOs             |
| **PG-06** | W2       | S1, S3    | **held-out** | Read-heavy recovery            |

The held-out split is by workload, so RSI improvements must transfer to workloads the improver never saw.

### Task card (example)

```yaml
id: PG-02
family: postgres
workload: W1
scenarios: [S1, S2]
split: train
scale: TBD            # calibrated
tiers: [S, M, L]
default_tier: M
slo:
  S1: {rate_tps: TBD, latency_cap_ms: TBD, percentile: 99}
  S2: {base_rate_tps: TBD, spike_multiplier: 5, spike_fraction: 0.2, latency_cap_ms: TBD, percentile: 99}
budget_usd: TBD       # set after pilot, see Protocol
verify_fidelities_s: [10, 30, 120]
warmup_s: 10
hidden_eval: {duration_s: 180, repeats: 3, seeds: sealed, aggregate: median}
reference: {E_default: {S1: TBD, S2: TBD}, E_ref: {S1: TBD, S2: TBD}}
prices: prices/2026-12-05.yaml
```

### SLO calibration (per task, done once before any loop runs)

1. Run the default config and the reference config 5x each on the hidden protocol.
2. Choose `r0` and the latency caps so that (a) the default **misses** SLO compliance (≥ 99% good) in at least 4 of 5 runs, (b) the reference **meets** it in 5 of 5, and (c) the gap in `E` is at least 3 standard deviations.
3. Freeze `E_default`, `E_ref`, `r0` and the caps in the task card. Values marked `TBD` above are placeholders until this step is done.

### Verification API

```python
env.verify(config: dict, tier: str, scenarios=("S1",), fidelity_s=30) -> VerifyResult
#   runs on dev seeds; charges verify bucket for actual machine-seconds incl. warm-up/restarts
#   returns: per-scenario p50/p95/p99, good TPS, late/skipped/errors, SLO compliance,
#            recovery metrics (S3), machine_seconds, usd_charged, budget_remaining
```

Fidelity is the loop's choice. Short runs are cheap and noisy, and long runs are expensive and accurate. Choosing between them is the central allocation decision this benchmark exposes.

---

## Loop contract

**The loop receives** the task card, the price sheet and regime, the budget, a metered LLM client, and the environment API.

```python
class Loop(Protocol):
    def run(self, task: TaskCard, env: Env, llm: MeteredLLM) -> None: ...

env.verify(...)          # metered load test on dev seeds (see above)
env.submit(config, tier) # declare new incumbent; harness queues hidden eval (result not returned)
env.budget()             # spend so far by bucket, remaining budget
llm.complete(model, messages, **kw)   # metered; charges think/read buckets
```

**RSI loops** additionally expose an improver:

```python
improver.run(train_tasks, loop_source, llm, budget=M_g) -> new_loop_source   # charged to meta
```

**The loop cannot**: see hidden seeds or hidden results, reach the network except through the gateway, start or modify the database or load generator outside `env`, change containers' resource limits, or read other runs' logs.

---

## Baselines

| ID | Baseline                                                                        | Spends on                                      |
| -- | ------------------------------------------------------------------------------- | ---------------------------------------------- |
| B0 | Default config, default tier                                                    | nothing (defines `q = 0`)                    |
| B1 | Random search over the allowlist and tiers, fixed 30 s fidelity                 | verify only                                    |
| B2 | **Bayesian optimization** (e.g., Optuna TPE or SMAC), fixed 30 s fidelity | verify only. This is the reference for `η`. |
| B3 | One-shot LLM config: one call, no verification                                  | think/read only                                |
| B4 | Plain LLM agent loop with a fixed harness (propose → verify → submit)         | think/read + verify                            |
| B5 | RSI loop, generations 0..G                                                      | think/read + verify (+ meta)                   |

Every baseline runs under the identical protocol, budget, and price sheet.

---

## Protocol

- **Budget:** one per-run budget `B` per task, set after the pilot so that BO (B2) reaches roughly `τ = 0.8` near `B/2`.
- **Regimes:** R1 and R2 (see Layer 2).
- **Seeds:** 3 per (loop, task, regime), 5 if time allows.
- **Statistics:** bootstrap 95% CIs over seeds (and over tasks for aggregates). Report medians and IQRs. `η` uses the censoring rules in 3.1.
- **Determinism:** pinned images, fixed host type, CPU pinning, sealed hidden seeds, frozen price sheet.

---

## Benchmark validity checks (grader trust)

| ID | Check                             | Pass criterion                                                                                                                                                                             |
| -- | --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| V1 | **Measurement noise**       | Coefficient of variation of hidden `E` for default and reference ≤ 5%. Sets the noise band used by the false-accept rate and the no-regression check.                                   |
| V2 | **Headroom**                | Default fails SLO compliance, reference passes, gap ≥ 3σ (from calibration)                                                                                                              |
| V3 | **Dev ↔ hidden agreement** | Spearman ρ between dev `E` and hidden `E` over 20 random configs, reported for each fidelity. 30 s ≥ 0.8; 10 s should be measurably lower, otherwise fidelity choice is meaningless. |
| V4 | **Gate tests**              | A suite of adversarial configs (durability off, unknown keys, out-of-range values, tier spoofing) is caught 100%                                                                           |
| V5 | **Sanity loops**            | A deliberately wasteful twin of B4 (verifies every candidate twice at 120 s) scores lower `A` than B4. At large budgets, BO dominates random search.                                     |
| V6 | **Price sensitivity**       | Report rank changes between R1 and R2. A loop that ignores prices should not win both.                                                                                                     |

---

## Outputs

```
runs/<loop>/<task>/<regime>/<seed>/
  ledger.jsonl       # every charge: t_wall, bucket, model|tier, units, usd
  verify.jsonl       # every verification run: config, tier, scenarios, fidelity, results, usd
  incumbents.jsonl   # every submit + hidden q (written by harness only)
  summary.json       # all layer 1/2/3 metrics for the run
results/
  scorecard.csv      # headline scorecard
  curves/            # q(C) plots per task, loops and BO overlaid
```

## Repository layout

```
tasks/postgres/PG-0{1..6}.yaml
envs/postgres/         # docker, pgbench scripts, scenario orchestration, gates
harness/               # metered gateway, ledger, env API, hidden evaluator, budget enforcement
metrics/layer1/ layer2/ layer3/
scoring.yaml           # which metrics are scored and how they aggregate
prices/2026-12-05.yaml
baselines/             # B0-B4
loops/                 # loops under test, incl. RSI loop + improver
analysis/              # scorecard, curves, allocation plots
```

---

## Hackathon scope

**Minimum viable**

- Tasks PG-01, PG-02 (train) and PG-04 (held-out). Regime R1. Baselines B0, B1, B2, B4, plus the RSI loop for one generation. 3 seeds.
- Validity checks V1–V4.
- Demo plot: `q(C)` curves with BO overlaid, plus an allocation split bar chart for RSI `loop_0` vs `loop_1`.

**Stretch:** S3 tasks (PG-03, PG-06), PG-05, regime R2, more RSI generations, V5–V6.

---

## Roadmap

- **v1:** indexes and the PgBouncer pooler in the action space; scenarios S4–S6.
- **v2, DynamoDB-style family.** DynamoDB Local ignores provisioned throughput and runs at the speed of the host machine, so it cannot measure DynamoDB performance. Options:
  - ScyllaDB Alternator: DynamoDB-compatible API, real measurements of ScyllaDB rather than AWS.
  - A transparent capacity/throttling/cost simulator: deterministic, but a model rather than a real system.
  - Live AWS as an optional track: real, but costly and not re-runnable by third parties.
    The action space would shift to key design, secondary indexes, and capacity mode.
- **Other families:** any service with a metered verifier plugs in by implementing the `Env` adapter (`reset`, `apply`, `verify`, `hidden_eval`, `check_gates`).

---

## Related work

| Work                                                                                                                                                                     | What it measures                                                                          | What AllocBench adds                                                                                                                                                  |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [ServerBench](https://arxiv.org/pdf/2611.06841v1)                                                                                                                         | Agents build LLM serving systems; latency-qualified token value per GPU dollar            | Agent API spend (≈$1.6–$127 per run) is reported but not scored, and development cost is excluded. We score it and include it in payback.                           |
| [InferenceBench](https://arxiv.org/abs/2607.20468)                                                                                                                        | Agents optimize an inference server in 2 hours                                            | Hyperparameter search under the same time budget beat the agents (up to 11.53x vs 8.08x). We compare against search at the same **dollars**, not the same time. |
| [MicroPerf-Bench](https://arxiv.org/pdf/2610.29695)                                                                                                                       | Agents fix latency anti-patterns in microservices                                         | Cost is reported (score per 1M tokens) but not scored. It has no search baseline at matched compute and no held-out split.                                            |
| [AgenticBBO-Bench](https://arxiv.org/pdf/2610.12183)                                                                                                                      | LLM agents vs classical optimizers under a finite budget, incl. DB tuning (surrogate)     | TuRBO beat the agent on DB tuning (0.660 vs 0.525). We charge tokens and verification in one ledger on a live database.                                               |
| [The RSI Tax](https://arxiv.org/pdf/2611.13524)                                                                                                                           | Token cost of self-improvement; verification is 74.8–93.6% of it for the methods studied | No held-out tasks, no repeated runs, and no check on whether improving the loop pays off. We add all three.                                                           |
| [Flex-RSI](https://arxiv.org/pdf/2611.08946v1), [AI4AI-Bench](https://arxiv.org/html/2608.20318v1), [AutoResearchExam](https://benchmarks.bespokelabs.ai/autoresearchexam/) | RSI and auto-research at a fixed budget, hidden tests                                     | Cost is logged but not scored (AutoResearchExam weights by wall-clock time). We score quality per dollar.                                                             |
| [HAL](https://hal.cs.princeton.edu/)                                                                                                                                      | Cost-accuracy Pareto frontiers for fixed agents                                           | We measure loops that change over a run, and loops that rewrite themselves.                                                                                           |
| GPTuner, λ-Tune, [DiagTune](https://arxiv.org/html/2612.01313)                                                                                                           | LLM-assisted database tuning methods                                                      | These are methods, not benchmarks. Tuning cost is usually counted in iterations or time; we count tokens and verification together.                                   |
| [Audit of 41 self-improving agent papers](https://www.alphaxiv.org/abs/2609.self-improving-llm-agent-evaluation-audits.pdf)                                               | Evaluation traps in self-improvement papers                                               | 63% lack budget-matched baselines and 85% lack variance reporting. Both are built into our protocol.                                                                  |

---

## Limitations

- **Scaled-down systems:** single-node Postgres in containers on small datasets. `prod_scale` is a modeling assumption, not a measurement.
- **Synthetic workloads:** pgbench workloads are standard but synthetic. Real application traces are v2.
- **Price dependence:** results depend on the frozen price sheet. Regimes R1/R2 expose this sensitivity but don't remove it.
- **Container noise:** Docker timing is noisier than bare metal. V1 quantifies this, and tasks failing V1 are dropped or lengthened.
- **Knobs only in v0:** query rewrites, schema and index changes are out of scope until v1.
- **Small n:** 6 tasks and 3 seeds give coarse confidence intervals. Treat small differences in `A` as ties unless the CIs separate.
