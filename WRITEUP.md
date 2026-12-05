# RecursiveEval: an exact cost profiler for recursive self-improvement

**One-line summary:** RecursiveEval attributes every dollar a recursive self-improvement (RSI) loop spends, by LLM call, thinking tokens, reading tokens and verification run, with exact, independently reconciled accounting. Builders can see where a loop's money goes and make RSI cheap enough for people without a lab budget.

*Frontier AI Evals Hackathon @ Cornell, Systems track. CLI name: `allocbench`.*

---

## At a glance

Darwin Gödel Machine-style RSI runs against live Postgres services on two tasks: a schema-design task (PGD-FANOUT-01) and a configuration-tuning task (PG-01). On the same hardware, the grader for a third task, multi-tenant scheduling (PGD-TENANT-01), cleanly separates good scheduling from bad.

| | |
|---|---|
| **371 / 371** ledger rows | re-derive **exactly** ($0.00 difference) from raw usage and the frozen price sheet, across both tasks |
| **158 / 158** LLM calls | priced from the provider's own reported token usage, none estimated |
| **55 / 55** verification runs | match to the cent between two independently written logs |
| **$0.6978111614 / $0.9083298020** | full RSI run totals (FANOUT / PG-01), each equal to the improver's separately kept budget count (difference < $10⁻¹⁵) |
| **74.7% / 18.8% / 6.6%** | verify / think / read: where the FANOUT run's money went |
| **79% and 95%** | verification's share of the seed agent's spend on FANOUT and on PG-01: measurement dominates on both tasks |
| **98.6% and 98.7%** | RSI money spent *evaluating* agents rather than *rewriting* them, on FANOUT and on PG-01 |
| **45×** | SLO efficiency of the loop's FANOUT feed design over the naive design, equal to the expert reference design's score on the same tier |
| **1.0** | maximum possible hidden score on PG-01: 9,007 / 9,007 transactions on time, on the cheapest tier, after $0.07 of loop spend |
| **0.992 vs 0.422** | TENANT grader on a laptop: median quiet-tenant SLO compliance under a fair-queuing reference vs naive FCFS |

---

## Why this matters: RSI is too expensive for most people

RSI loops are powerful and out of reach for most people. The Darwin Gödel Machine paper estimates that **a single DGM run on SWE-bench costs about USD 22,000** in API spend ([Zhang et al., 2025, appendix](https://arxiv.org/pdf/2505.22954)). A student, a hobbyist, a startup or a university lab cannot spend that to try one idea, let alone the repeated seeds a sound result needs.

The way to make these loops cheaper is the same as for any expensive program: **profile it first.** You can't optimize what you can't attribute. Today's evaluations report a final score and, at best, one total token count. That doesn't tell you whether the money went to reasoning, re-reading a growing context, running the evaluator, or rewriting the loop.

RecursiveEval is a **cost profiler for improvement loops**. It attributes every dollar to the exact LLM call or verification run that spent it, splits it into thinking, reading and measuring, and tags it with the loop component responsible. The accounting is exact and reconciles across independent records, so builders can trust the profile when deciding what to cut.

---

## 1. What we measure

### 1a. Every dollar, attributed (the core measurement)

Every charge a loop makes goes through one metered gateway and is written as a row to an append-only ledger. A row records the **raw units** (tokens or machine-seconds) and the **dollars**, and is tagged with:

| Tag | Values | What it tells you |
|---|---|---|
| **Bucket** | `think`: output tokens, reasoning tokens counted separately<br>`read`: input tokens, cached tokens counted separately<br>`verify`: machine-seconds of a load test | Is the loop paying to reason, to re-read context, or to measure? |
| **LLM call** | call id, model, latency, provider-reported usage | Cost of each individual call, and how it grows over a run |
| **Verification run** | verify id, tier, fidelity (10/30/120 s), machine-seconds | Cost of each measurement and what it measured |
| **Purpose** | e.g. `tuner:Candidate Proposer`, `selfimprove:diagnose`, `selfimprove:rewrite` | Which component of the loop spent it |
| **Phase** | `task` (solving) or `meta` (self-improving) | What self-improvement cost compared with the work it improved |

**How each dollar is computed:**

- **LLM dollars** = provider-reported token usage × list price, frozen on one date (`prices/2026-12-05.yaml`). Cached input and reasoning tokens are tracked separately, so the split between reading and thinking is exact.
- **Verification dollars** = measured machine-seconds (including Postgres start-up, data load and warm-up) × container list price (Modal Sandbox rates) × `prod_scale` 16, because a small task container stands in for production-size staging hardware.

Because the raw units are stored, **any run can be re-priced exactly** under another model's prices, another hardware price or another regime, without re-running it (see 5.5).

### 1b. Service quality per dollar

The loop's job is to make a real service meet its SLOs cheaply. Quality is **SLO efficiency**: good transactions (no error, within the latency cap) per infrastructure dollar, measured on hidden runs the loop never sees. Plotting quality against cumulative loop spend gives the curve `q(C)`. From it we compute anytime efficiency `A` (area under the curve on a log-budget axis) and cost-to-target `C(τ)`.

### 1c. Whether self-improvement pays for itself

For RSI loops we measure **acceleration** `α = C_g(τ) / C_{g+1}(τ)` (did the next generation reach the same quality for fewer dollars?) and **meta-payback** `N` (how many future tasks before the self-improvement spend is recovered). Both are implemented as train-task proxies in `harness/report.py`.

---

## 2. Why existing evals miss it

| Kind of eval | What it does | What it misses |
|---|---|---|
| **RSI / auto-research benchmarks** ([Flex-RSI](https://arxiv.org/pdf/2611.08946v1), [AI4AI-Bench](https://arxiv.org/html/2608.20318v1), [AutoResearchExam](https://benchmarks.bespokelabs.ai/autoresearchexam/)) | Score the final artifact at a fixed budget | Cost is logged but not scored, and there is no breakdown of where the budget went |
| **Systems benchmarks** ([ServerBench](https://arxiv.org/pdf/2611.06841v1), [InferenceBench](https://arxiv.org/abs/2607.20468), [MicroPerf-Bench](https://arxiv.org/pdf/2610.29695)) | Score the service an agent builds | The agent's own spend (about $1.6–$127 per run in ServerBench) is reported beside the score but left out of it |
| **Cost analyses of self-improvement** ([The RSI Tax](https://arxiv.org/pdf/2611.13524)) | Count the token cost of self-improvement and find verification is 74.8–93.6% of it | No held-out tasks, no repeated runs, and no check on whether improving the loop pays off |
| **Cost-aware leaderboards** ([HAL](https://hal.cs.princeton.edu/)) | Cost–accuracy Pareto frontiers | They evaluate fixed agents, not loops that rewrite themselves |
| **Self-improvement papers** ([audit of 41 papers](https://www.alphaxiv.org/abs/2609.self-improving-llm-agent-evaluation-audits.pdf)) | — | 63% lack budget-matched baselines and 85% lack variance reporting |

Four gaps keep anyone from making these loops cheaper:

1. **No attribution.** A total dollar figure doesn't say whether to switch models, shorten prompts, measure less, or measure more cheaply. RecursiveEval attributes cost per call, per verification run, per bucket and per component.
2. **Metering that self-modifying code can bypass.** An RSI loop rewrites its own code, so a cost meter inside the loop can be edited away. RecursiveEval meters at the gateway and the environment API, outside the loop's reach. In our run, the rewritten generation-2 agent was metered as completely as the seed agent.
3. **Measurement isn't priced as machine time.** In real systems work, the evaluator is a load test that costs compute time, not only tokens. RecursiveEval prices verification in machine-seconds in the same ledger as tokens.
4. **No accounting you can check.** Published cost figures are rarely re-derivable. Every RecursiveEval dollar re-derives from raw units and a frozen price sheet, and reconciles across independent records (5.1).

---

## 3. Tasks

Each task gives a loop a naively designed or misconfigured Postgres 17 service, SLOs, a dollar budget, and a metered `env.verify` call that runs a real load test in resource-capped Docker containers. We chose a real database because the evaluator costs real machine time, as it does for RSI loops outside toy settings.

### PGD-FANOUT-01: social feed fan-out (design task, the headline RSI run)

The loop submits a **SQL bundle** (tables, indexes, triggers and functions), Postgres knobs and a hardware tier. The bundle implements a feed service:

- `sut.post(post_id, author)` to record a post
- `sut.get_feed(user_id, n)` to return the newest `n` posts from accounts the user follows
- `sut.tick()` for optional background work

| Parameter | Value |
|---|---|
| Users | 10,000, Pareto-distributed follow counts, 20 celebrity accounts |
| SLO | 600 tps, p99 ≤ 25 ms, feeds fresh within 2 s |
| Tiers | S (1 vCPU / 1 GB), M (2 / 2), L (4 / 4), each priced |
| Hidden in sealed runs | read/write mix (60–95% reads), follower skew, celebrity post share |

The best design (fan-out on write, fan-out on read, or a hybrid) depends on the hidden workload mix, so the loop has to measure instead of hard-coding one.

### PGD-TENANT-01: multi-tenant scheduling (design task, calibrated)

Eight tenants share one Postgres database behind a harness-owned proxy with 32 pooled connections. The loop writes the proxy's **scheduling policy** in Python: which waiting request runs next, which to reject, which to cancel. One tenant is noisy, and which one and how is hidden. Hand calibration shows large headroom between a naive FCFS policy and a cost-aware fair-queuing reference:

| Noisy tenant behavior | Worst quiet tenant's SLO compliance, FCFS → reference | Good requests, FCFS → reference |
|---|---|---|
| Heavy (expensive reports) | 0.875 → **0.992** | 5,719 → 6,333 |
| Flood (8× rate) | 0.001 → **0.999** | 1,067 → 12,013 |
| Burst (15× for 2 s every 8 s) | 0.417 → **0.996** | 4,419 → 9,417 |

The same separation reproduces on a laptop under our sealed hidden workload (5.8).

### Knob-tuning tasks

PG-01 (OLTP, steady load) and PG-02 (OLTP with 5× flash traffic) for training, and PG-04 (Zipfian read-heavy with bursts) held out. The split is by workload, so improvements an RSI loop makes have to transfer to workloads it never saw. The loop tunes 24 memory, CPU, WAL and planner knobs plus a hardware tier against a 300 tps, p99 ≤ 50 ms SLO, with a correctness gate on account balances. PG-01 is profiled end to end in 5.7.

### Loops

- **DGM-style RSI loop** (`harness/dgm.py`, `loops/dgm`): keeps an archive of agents. Each generation it diagnoses a parent's run logs, rewrites the agent's code, and evaluates the child.
- **ADAS port** (`loops/adas`): meta-agent search over agent designs.

---

## 4. Grader

### The cost grader: metering you can trust

The loop rewrites itself and is rewarded for scoring well, so the meter has to be impossible to avoid and impossible to fool.

- **One door.** The loop process sees only a gateway URL and a run key. Every LLM call goes through the gateway's OpenAI-compatible proxy, and every load test goes through `env.verify`.
- **Provider-reported usage.** Token counts come from the provider's `usage` field on each response, including cached-input and reasoning tokens.
- **Measured machine time.** Verification is charged for the machine-seconds the run actually used, including database start-up and warm-up.
- **Reserve, then settle.** Before a call runs, its worst case is reserved against the budget. Afterwards it is settled at the actual cost, so the hard budget can never be overrun.
- **Fails closed.** Requests that can't be metered exactly are refused: streaming, unpriced models, or no output cap. A response missing `usage` would be charged at its worst case. In our runs that never happened: **0 of 158 calls** across both tasks lacked usage.
- **Harness-assigned tags.** `phase` comes from the harness-issued run key, never from the loop.
- **Rate-limit aware** (from the PG-01 run on). The gateway enforces a host-wide, per-model request limit and honors the provider's `Retry-After`, so long runs back off instead of failing. Each call's wait is recorded in the ledger (`rate_wait_s`) and is never charged.
- **One measurement at a time** (from the PG-01 run on). Load tests take a host-wide lock, so concurrent loops on the same machine never share CPUs during a measurement.

### The quality grader

- **Hidden evaluation.** Submitted designs are re-run on sealed seeds with hidden workload parameters. The loop never sees the results and is not charged for them.
- **Score.** `(on-time transactions / offered) × (cheapest tier price / chosen tier price)`, which charges for over-provisioning.
- **Correctness gates** (any failure scores 0): valid feeds, fresh feeds (≥ 98% of in-run probes), exact settled feeds, error rate ≤ 0.1%. Durability settings are fixed. Candidate code runs with forced `SECURITY DEFINER` and a fixed `search_path`. Grader probes send the exact statement the load uses, so a candidate can't serve the grader differently.
- **Adversarially tested.** Caught every attack we tried: empty feeds, fabricated post ids, posts delayed about 4 s, and a psql shell escape. In the live run the gates also caught a bundle that met the latency SLO easily (p99 5.2 ms, 100% on time) but dropped posts from feeds, and scored it 0.
- **Sandboxed policies (TENANT).** The policy runs as an unprivileged user with an empty environment, so it can't read the database password or break the proxy protocol.

---

## 5. Results

**Setup.** DGM-style RSI runs with model `qwen4-35b-a3b` via Vercel AI Gateway, real Postgres 17 + pgbench in local Docker, $3.00 meta budget, $0.50 per agent evaluation, 30 s sealed hidden evaluation, all on a single laptop. **PGD-FANOUT-01:** a complete two-generation run, 37 minutes of pipeline wall-clock (5.1–5.6). **PG-01:** a complete two-generation run, 31 minutes of pipeline wall-clock (5.1, 5.7). **PGD-TENANT-01:** a repeated grader battery on the same machine (5.8).

### 5.1 The accounting is exact

We re-derived the dollars on every ledger row from its raw units and the frozen price sheet, and cross-checked three independent records. The same checks pass on a second task:

| Check | PGD-FANOUT-01 | PG-01 |
|---|---|---|
| Every ledger row re-priced from raw tokens / machine-seconds | **233 / 233 exact**, max difference $0.00 | **138 / 138 exact**, max difference $0.00 |
| LLM calls priced from provider-reported usage (not estimates) | **103 / 103** | **55 / 55** |
| Verification runs: ledger vs the separately written `verify.jsonl` | **27 / 27 match**, max difference $0.00 | **28 / 28 match**, max difference $0.00 |
| Per-run ledger totals vs each run's `summary.json` buckets | **5 / 5 runs exact** | **4 / 4 runs exact** |
| Sum of ledgers vs the DGM improver's own meta-budget count | **$0.6978111614 = $0.6978111614** | **$0.9083298020 = $0.9083298020** |
| Spend vs hard budgets | Every run stayed within its budget | Every run stayed within its budget |

**Every dollar in this write-up can be traced to a single LLM call or a single verification run.**

### 5.2 Where the money went: the whole RSI run

| Bucket | Units | USD | Share |
|---|---|---|---|
| **verify** | 27 load tests, 497.5 machine-seconds | $0.5210 | **74.7%** |
| **think** | 364,092 output tokens (181,635 reasoning) | $0.1311 | **18.8%** |
| **read** | 762,969 input tokens (584,704 cached) | $0.0458 | **6.6%** |
| **Total** | 103 LLM calls + 27 verification runs | **$0.6978** | |

| Purpose (loop component) | USD | Share |
|---|---|---|
| Verification runs | $0.5210 | 74.7% |
| `tuner:Candidate Proposer` (the agent's own LLM calls) | $0.1672 | 24.0% |
| `selfimprove:diagnose` | $0.0048 | 0.7% |
| `selfimprove:rewrite` | $0.0048 | 0.7% |

### 5.3 Per-evaluation profile: what changed when the loop rewrote itself

The profiler compares two full agent evaluations, the seed agent (generation 0) and the rewritten agent (generation 2), bucket by bucket:

| | Gen 0: seed agent | Gen 2: rewritten agent | Change |
|---|---|---|---|
| think | $0.0562 (15.0%) | $0.0661 (21.1%) | +$0.0099 |
| read | $0.0230 (6.2%) | $0.0203 (6.5%) | −$0.0027 |
| verify | $0.2946 (78.8%) | $0.2264 (72.4%) | −$0.0682 |
| **Total** | **$0.3738** | **$0.3127** | **−$0.0611** |
| LLM calls (avg $/call) | 45 ($0.00176) | 53 ($0.00163) | +8 calls |
| Input tokens (cached share) | 383,559 (65.7%) | 337,736 (92.2%) | +26.5 pts cached |
| Output tokens (reasoning) | 156,162 (70,916) | 183,604 (101,999) | +44% reasoning |
| Verification runs (avg $/run) | 15 ($0.0196) | 12 ($0.0189) | −3 runs |
| Machine-seconds | 285.4 | 212.2 | −73.2 s |

This is the README's **allocation split** in practice. The rewrite moved the loop toward more thinking and less measuring, with a much higher prompt-cache hit rate, and the profiler shows each change to the cent.

### 5.4 Where RSI money goes: evaluating, not rewriting

| RSI component | USD | Share |
|---|---|---|
| Evaluating agents on the train task (3 evaluations) | $0.6881 | **98.6%** |
| Self-modification: diagnose + rewrite (2 steps, 4 LLM calls) | $0.0097 | **1.4%** |

**One self-rewrite cost about 1/70th of one full agent evaluation** ($0.005 vs $0.31–$0.37). So for RSI loops like this one, the first place to save money is evaluation: fewer or shorter child evaluations, a fidelity ladder from 10 s to 120 s runs, early stopping, and cheap static checks before paying for a load test. The rewrite model is a much smaller lever.

### 5.5 Exact re-pricing: the dominant cost depends on your prices

Because every row stores raw units, the whole run can be re-priced exactly under other price sheets. The tokens and machine-seconds below are the run's own; only the prices change.

| Price sheet | LLM $ | Verify $ | Total | Verify share |
|---|---|---|---|---|
| **As run:** qwen4-35b-a3b, production-scale staging (R1) | $0.18 | $0.52 | $0.70 | **75%** |
| Claude Sonnet 5.5 list prices, R1 | $4.06 | $0.52 | $4.58 | 11% |
| Claude Opus 5.5 list prices, R1 | $8.11 | $0.52 | $8.63 | 6% |
| qwen, raw container price (`prod_scale` 1) | $0.18 | $0.03 | $0.21 | 16% |
| qwen, expensive measurement (R2, 10×) | $0.18 | $5.21 | $5.39 | 97% |

With an inexpensive open model, measurement is three quarters of the bill. At frontier-model prices the same trace is 94% thinking and reading and costs 12× more. **No single published cost split applies to your setup. The right optimization depends on your prices, which is why exact, per-row profiling matters.**

### 5.6 What the loop achieved

The profile is attached to real engineering results. Within **$0.13 of loop spend** (34% of its evaluation), the seed agent designed a hybrid fan-out feed service: popular authors are merged at read time, everyone else is materialized per follower. On the sealed hidden run, that design:

- completed **99.8% of offered transactions within the 25 ms latency cap** at 600 tps,
- reached **45× the SLO efficiency** of the naive join-on-read design (11.35 M vs 0.25 M good transactions per infrastructure dollar),
- **matched the hand-written expert reference design** on the same tier (score 0.499 vs 0.499),
- passed every correctness gate: fresh-probe fraction 1.0, zero invalid feed items, zero missing settled posts, zero errors.

In development runs it then found variants on the cheapest tier scoring up to 0.97 of the best achievable efficiency.

### 5.7 A second task: PG-01 configuration tuning reaches the maximum score

The same loop, unchanged, was pointed at PG-01: tune a misconfigured OLTP Postgres (pgbench) to sustain 300 tps at p99 ≤ 50 ms for the fewest infrastructure dollars. The seed agent:

- reached the **maximum possible hidden score, 1.0**: **9,007 of 9,007** transactions on time on the sealed run, p99 **9.2 ms** against the 50 ms cap, 300 good tps, balance-invariant gate passed;
- got there by **right-sizing to the cheapest tier**. Its first submission held the SLO on tier M (2 vCPU / 2 GB). It then found a configuration that holds the same SLO on tier S (1 vCPU / 1 GB), which **doubles SLO efficiency** over the default configuration (11.38 M vs 5.67 M good transactions per infrastructure dollar);
- found it on its **second load test, after only $0.067 of loop spend** (13% of its $0.50 evaluation budget).

The profile looks like FANOUT's, only more so:

| Bucket | PGD-FANOUT-01 seed agent | PG-01 seed agent |
|---|---|---|
| verify | $0.2946 (**78.8%**) | $0.4327 (**94.7%**) |
| think | $0.0562 (15.0%) | $0.0149 (3.3%) |
| read | $0.0230 (6.2%) | $0.0092 (2.0%) |
| **Total** | **$0.3738** | **$0.4568** |
| Verification runs / LLM calls | 15 / 45 | 17 / 26 |

On a tuning task the agent needs very little reasoning per step: each LLM call proposes a configuration, and the load test is what costs money. Over the full two-generation PG-01 run ($0.908), **98.7% went to evaluating agents and 1.3% to self-modification**, almost exactly FANOUT's 98.6% / 1.4% split (5.4). **Across two very different tasks, measurement is where RSI money goes**, so a cheaper evaluator is the single biggest lever for affordable self-improvement.

### 5.8 The TENANT grader separates good scheduling from bad, on a laptop

A grader is only useful if it ranks policies correctly on the hardware people actually have. We ran the hand-written fair-queuing reference and the naive FCFS policy three times each (varied seeds) on PGD-TENANT-01's sealed hidden workload: eight tenants, one hidden noisy tenant issuing heavy reports, quiet-tenant rate 33 requests/s, 30 s.

| Policy | Worst quiet tenant's SLO compliance (min / **median** / max) | Cheap-op p99 (median across tenants, per run) |
|---|---|---|
| Fair-queuing reference | 0.987 / **0.992** / 0.994 | **10–16 ms** |
| FCFS (default) | 0.183 / **0.422** / 0.970 | up to **3.5 s** |

Under FCFS, the noisy tenant's heavy reports hold up everyone else, and tail latency grows from about 10 ms to seconds. The grader separates the two policies clearly on a single laptop, before any RSI run on the task.

### 5.9 Where the profile says to cut next

The per-run profile points directly at concrete savings:

- **Check which levers are capped before fine-tuning.** The score caps tier M at 0.5. Two verification runs (21% of the seed agent's verify spend) refined a design on M that was already at the cap. The 2× lever was moving to tier S.
- **Validate bundles locally before paying for a load test.** A syntax and interface check would save about 7% of verify spend.
- **Shift evaluation, not rewriting.** At 98.6% of RSI spend, child evaluation is where a cheaper loop comes from (5.4).
- **Cache measurements.** About 23% of the PG-01 seed agent's verification spend re-measured configurations it had already measured (17 runs, 13 distinct configurations). A measurement cache keyed on the normalized configuration would recover it for free.
- **Stop when the score is maxed.** The PG-01 seed's own load test showed a perfect 1.0 at $0.067 of spend, on the configuration it then submitted. A loop that reads its own profile can stop there and save the $0.39 it spent afterwards (85% of its evaluation spend).

---

## Roadmap

- **Scale the study:** with FANOUT and PG-01 profiled and the TENANT grader separating policies on local hardware, next come the PGD-TENANT-01 RSI run, 3+ seeds per task, and calibrating all task cards (5 repeats, noise band).
- **Mechanism ablations:** verification modes and meta-improvement modes (current / plus / heavy) are implemented in the harness and tested end to end offline; the 12-run grid is ready to launch.
- **Matched-dollar baselines:** add Bayesian optimization and random search at the same budget, to report `η` (loop vs search) alongside `A`.
- **Held-out payback:** run frozen generations on held-out tasks to measure `α` and meta-payback on workloads the improver never saw.
- **Cost-aware RSI:** feed the ledger back to the improver, so a loop can optimize its own cost profile.

## Reproduce

Requires a Vercel AI Gateway key in `ALLOCBENCH_UPSTREAM_API_KEY` and a secret `ALLOCBENCH_HIDDEN_SALT`.

```bash
uv sync --extra dev && uv run pytest -q     # fake LLM + fake bench, no network
R=runs/fanout_qwen
uv run python -m harness.cli calibrate --task PGD-FANOUT-01 --bench local-docker --smoke --runs $R
uv run python -m harness.cli dgm --bench local-docker --launcher docker --smoke --runs $R \
  --model alibaba/qwen4-35b-a3b --max-tokens 12000 --reasoning-max-tokens 2000 \
  --train PGD-FANOUT-01 --meta-budget 3.0 --generations 2 --selfimprove-size 1 \
  --child-budget 0.5 --step-budget 0.5 --run-timeout-s 3600
uv run python -m harness.cli report $R/dgm/improver/R1/seed0
```

For PG-01, use `R=runs/pg01_qwen` and `--task PG-01` / `--train PG-01`.

Ledgers: `runs/{fanout_qwen,pg01_qwen}/dgm/improver/R1/seed0/agents/<agent>/{eval/<task>,step}/ledger.jsonl`, one JSON row per charge.
