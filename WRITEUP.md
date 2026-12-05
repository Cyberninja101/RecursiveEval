# RecursiveEval: profiling what recursive self-improvement costs

**One-line summary:** RecursiveEval records every dollar a recursive self-improvement (RSI) loop spends in one ledger: model thinking, context reading, verification runs on a live Postgres service, and the self-rewrite itself. It scores the service quality bought per dollar and shows where the loop wastes money, so RSI loops can become cheap enough for people without a lab budget to run.

*Frontier AI Evals Hackathon @ Cornell, Systems track. Code name in the CLI: `allocbench`.*

---

## Motivation: RSI is too expensive for most people

RSI loops are powerful, and running one is out of reach for most people. The Darwin Gödel Machine paper estimates that **a single DGM run on SWE-bench costs about USD 22,000** in API spend, and its baselines about USD 10,000 per run ([Zhang et al., 2025, appendix](https://arxiv.org/pdf/2505.22954)). A student, a hobbyist, a startup or an academic group cannot pay that to try one idea, let alone run the repeated seeds a sound result needs.

To make these loops cheaper, you first have to know **where the money goes**. Today's evaluations give a final score at a fixed budget and, at best, one total token count. That doesn't tell you whether a loop's money went to reasoning, to re-reading a growing context, to running its evaluator, to rewriting itself, or to work it threw away. Without that breakdown, nobody can tell which part of the loop to make cheaper.

RecursiveEval is a benchmark and a **cost profiler for improvement loops**. One goal of the project is to let anyone profile the cost of an RSI loop, see which component dominates under their own prices, and target that component.

---

## 1. What we measure

We measure three things for every run, each built on the one before it.

### 1a. Where every dollar goes (the cost profile)

Every charge a loop makes goes through one metered gateway and is written to an append-only ledger. Each row is tagged with:

| Tag | Values | Example question it answers |
|---|---|---|
| **Bucket** | `think` (output and reasoning tokens), `read` (input and cached-input tokens), `verify` (machine-seconds of load tests) | "Is this loop paying mostly to reason or mostly to measure?" |
| **Phase** | `task` (solving a task) or `meta` (improving the loop itself) | "How much did the self-improvement cost compared with the work it improved?" |
| **Purpose** | e.g. `tuner:Candidate Proposer`, `selfimprove:diagnose`, `selfimprove:rewrite` | "Which component of the loop is expensive?" |
| **Verify detail** | tier, fidelity (10/30/120 s), machine-seconds, outcome (complete / candidate error / gate failure) | "How much measurement was wasted on candidates that never loaded?" |

All charges are converted to dollars with a **price sheet frozen on one date** (`prices/2026-12-05.yaml`), so runs stay comparable after provider prices change. Verification is priced as real machine time: the Modal Sandbox list price for the service and load-generator containers, scaled by `prod_scale = 16` because a small task container stands in for a production-size staging machine.

### 1b. Service quality per dollar

The loop's job is to make a real service meet its SLOs cheaply. Quality is **SLO efficiency**: good transactions (no error, within the latency cap) per dollar of infrastructure. It is measured only on hidden evaluation runs the loop never sees. Plotting quality against cumulative loop spend gives a curve `q(C)`, and the benchmark scores the area under it on a log-budget axis (anytime efficiency `A`), the cost to reach a target quality `C(τ)`, and efficiency against Bayesian optimization given the same dollars (`η`).

### 1c. Whether self-improvement paid for itself

For RSI loops, we ask whether money spent improving the loop (`meta`) made it **cheaper at reaching the same quality on held-out tasks**:

- **Acceleration** `α = C_g(τ) / C_{g+1}(τ)`: above 1 means generation `g+1` reached the target for less.
- **Meta-payback** `N = meta spend / savings per held-out task`: how many future tasks it takes before the self-improvement spend is recovered.

---

## 2. Why existing evals miss it

| Kind of eval | What it does | What it misses |
|---|---|---|
| **RSI / auto-research benchmarks** ([Flex-RSI](https://arxiv.org/pdf/2611.08946v1), [AI4AI-Bench](https://arxiv.org/html/2608.20318v1), [AutoResearchExam](https://benchmarks.bespokelabs.ai/autoresearchexam/)) | Score the final artifact at a fixed budget | Cost is logged but not scored. There is no breakdown of where the budget went, so they cannot tell a cheap loop from an expensive one that reached the same score. |
| **Systems benchmarks** ([ServerBench](https://arxiv.org/pdf/2611.06841v1), [InferenceBench](https://arxiv.org/abs/2607.20468), [MicroPerf-Bench](https://arxiv.org/pdf/2610.29695)) | Score the service an agent builds | The agent's own spend (about $1.6–$127 per run in ServerBench) is reported but left out of the score. None compares the agent with plain search given the same dollars. |
| **Cost analyses of self-improvement** ([The RSI Tax](https://arxiv.org/pdf/2611.13524)) | Count the token cost of self-improvement and find verification is 74.8–93.6% of it for the methods studied | Tokens only: verification that runs a real system is not priced as machine time. No held-out tasks and no repeated runs. They don't check whether improving the loop ever pays off. |
| **Cost-aware agent leaderboards** ([HAL](https://hal.cs.princeton.edu/)) | Cost–accuracy Pareto frontiers | They evaluate fixed agents, not loops whose behavior changes during a run or that rewrite themselves. |
| **Self-improvement papers in general** ([audit of 41 papers](https://www.alphaxiv.org/abs/2609.self-improving-llm-agent-evaluation-audits.pdf)) | — | 63% lack budget-matched baselines and 85% lack variance reporting. |

The gaps that block cost reduction are:

1. **No attribution.** A total dollar figure can't tell you whether to switch models, measure less, measure more cheaply, or stop rewriting the loop.
2. **Unsound metering.** An RSI loop rewrites its own code, so a cost meter inside the loop can be edited away. We meter at the gateway and the environment API, outside the loop's reach.
3. **No price sensitivity.** Whether thinking or measuring dominates depends on what each costs. Our pilot shows the dominant bucket **flips** when only the model price changes (see Results), so a single published cost split does not carry over to your setup. You have to profile your own loop.
4. **No payback test.** Nobody checks whether the meta spend comes back as cheaper runs on tasks the improver never saw.

---

## 3. Tasks

Each task gives a loop a misconfigured or naively designed Postgres 17 service, SLOs, a dollar budget, and a metered `env.verify` call that runs a real load test. We chose Postgres because its evaluator costs real machine time, as it does for most RSI loops outside toy settings.

### Task run in the pilot: PGD-FANOUT-01 (social feed fan-out, design task)

The loop submits a **SQL bundle** (tables, indexes, triggers and functions) plus Postgres knobs and a hardware tier. It must implement:

- `sut.post(post_id, author)` to record a post
- `sut.get_feed(user_id, n)` to return the `n` newest posts from accounts the user follows
- `sut.tick()` for optional background work

| Parameter | Dev value | Hidden (sealed runs) |
|---|---|---|
| Users | 10,000, Pareto-distributed follow counts, 20 celebrity accounts | same |
| Read fraction | 0.85 | drawn from 0.60–0.95 |
| Follower skew / celebrity post share | fixed | drawn from ranges |
| SLO | 600 tps, p99 ≤ 25 ms, feeds fresh within 2 s | same |
| Tiers | S (1 vCPU / 1 GB), M (2 / 2), L (4 / 4), priced | same |

The right design (fan-out on write, fan-out on read, or a hybrid with celebrity accounts handled by pulling at read time) depends on the hidden workload mix. The loop has to measure instead of hard-coding a design. A naive join-on-read bundle sets the floor and a hybrid reference bundle sets the ceiling.

### Knob-tuning tasks (designed; task cards written, not yet calibrated)

| ID | Workload | Scenarios | Split |
|---|---|---|---|
| PG-01 | pgbench OLTP | steady | train |
| PG-02 | pgbench OLTP | steady + 5× flash traffic | train |
| PG-04 | Zipfian read-heavy | steady + flash traffic | **held-out** |
| PG-03, 05, 06 | OLTP + crash recovery, HTAP, read-heavy + crash | | designed only |

The held-out split is by workload, so improvements an RSI loop makes on train tasks have to transfer to workloads the improver never saw.

### Loops under test

- **DGM-style RSI loop** (`loops/dgm`, `harness/dgm.py`): keeps an archive of agents. Each generation it diagnoses a parent's run logs, rewrites the agent's code, and evaluates the child on the train tasks.
- **ADAS port** (`loops/adas`): meta-agent search over agent designs.
- **Baselines (designed):** default config, random search, Bayesian optimization at matched dollars, a one-shot LLM call, and a fixed propose → verify → submit agent.

---

## 4. Grader

The grader has to be trusted by a loop that rewrites its own code and is paid for scoring well, so every part of it sits outside the loop's reach.

### Quality (Layer 1)

- **Hidden evaluation.** Each incumbent the loop submits is re-run by the harness on **sealed seeds** with **hidden workload parameters**. The loop is never shown the result and is not charged for it.
- **Score.** `score = (on-time transactions / offered transactions) × (cheapest tier price / chosen tier price)`, which equals `E / E_ceiling`. A perfect design on tier S scores 1.0. The same design on tier M, which costs twice as much, scores 0.5. Once a task is calibrated, `q` is normalized between the naive and reference designs.
- **Hard gates.** Failing any gate sets the score to 0:
  - **Valid feeds:** every returned id is a distinct post by a followed account, newest first.
  - **Fresh feeds:** at least 98% of in-run probes hold every qualifying post older than 2 s.
  - **Settled feeds:** feeds are exact after load stops.
  - **Errors:** at most 0.1% of transactions fail.
  - Durability settings are fixed. Candidate functions are forced to `SECURITY DEFINER` with a fixed `search_path`. Grader probes send the exact statement the load uses, so a candidate can't serve the grader differently from real traffic.
- **Adversarial checks.** Every attack we tried was caught: empty feeds, fabricated post ids, posts delayed about 4 s behind a tick (only 64% fresh), and a psql `\!` shell escape (rejected at load).
- **In the pilot run,** the gates zeroed a submitted bundle that failed to load, and a bundle that met the latency SLO easily but dropped posts from feeds (5.5).

### Cost (Layer 2)

- **Metering at the gateway, not in the loop.** The loop process sees only a gateway URL and a run key. Every LLM call and every `env.verify` is charged there. The `task` or `meta` phase comes from the harness-issued key, never from the loop.
- **Hard budget with worst-case holds.** Each charge is reserved at its worst case before it runs, then settled at the actual cost. A charge that doesn't fit is refused (HTTP 402).
- **Fails closed.** The gateway refuses streaming, unpriced models and requests with no output cap. An upstream response missing `usage` is charged at the worst case.

### Tradeoff (Layer 3)

Built from the hidden `q(C)` step curve: anytime efficiency `A` (log-budget area), cost-to-target `C(τ)` for τ ∈ {0.5, 0.8, 0.95}, `η` against Bayesian optimization at matched dollars, verification diagnostics (verify dollars per real improvement, false-accept rate, re-measure share, fidelity mix), and the RSI metrics `α` and meta-payback `N`.

---

## 5. Results (pilot cost profile)

> **Status.** This is a snapshot taken on 2026-12-05 at 17:30 EST while the run was still going. It is **one seed** on **one train task** (PGD-FANOUT-01), with a shortened "smoke" hidden-evaluation protocol (30 s × 1 repeat, at most 3 hidden evaluations per run) and an **uncalibrated** task. Anytime efficiency `A`, normalized `q`, `η` against BO, held-out transfer, `α` and meta-payback are **not measured yet**. Treat this as a demonstration of the profiler, not as a ranking.
>
> **Setup.** DGM-style loop, model `qwen4-35b-a3b` via Vercel AI Gateway ($0.06 / $0.36 per million input / output tokens), real Postgres 17 + pgbench in local Docker. Meta budget $3.00, $0.50 per child evaluation, 2 generations. Verification dollars are **modeled**: Modal list price × `prod_scale` 16 (regime R1), not money actually billed.

### 5.1 Cost profile of one loop run (generation 0, seed agent on PGD-FANOUT-01)

| Bucket | USD | Share |
|---|---|---|
| think (output + reasoning tokens) | $0.056 | 15.0% |
| read (input tokens) | $0.023 | 6.2% |
| verify (285 machine-seconds over 15 load tests) | $0.295 | **78.8%** |
| **Total** | **$0.374** of $0.50 | |

45 LLM calls (383,559 input tokens, 251,904 of them cached; 156,162 output tokens including 70,916 reasoning), 15 verification runs, all at the cheapest 10 s fidelity. 978 s of wall-clock time.

### 5.2 Where one RSI generation's money goes

| Component | USD | Share of meta spend |
|---|---|---|
| Evaluating the parent agent on the train task | $0.3738 | **98.3%** |
| Self-modification: diagnose ($0.0024) + rewrite ($0.0027) | $0.0050 | 1.3% |
| Evaluating the child (g1_0), which crashed | $0.0016 | 0.4% |
| **Meta spend through generation 1** | **$0.3805** | |

**Writing a new version of the loop costs about 1/75th as much as finding out whether it is any good.** Here, a cheaper or smarter rewrite model would not lower RSI cost much. Cheaper evaluation would: fewer or shorter child evaluations, a fidelity ladder, early stopping of bad children, and static checks before paying for a run. Generation 1's child crashed on its first call (`AttributeError: 'Info' object has no attribute 'field'`), so it never entered the archive. The failed rewrite cost $0.0066 in total, which is a cheap failure because the harness caught it before any verification spend.

### 5.3 The dominant cost flips with prices, so you have to profile

We re-priced the **same token trace and the same machine-seconds** from 5.1 under other price sheets. This is counterfactual repricing, not a measurement: a different model would also behave differently.

| Pricing | LLM $ | Verify $ | Verify share |
|---|---|---|---|
| **As run:** qwen4-35b-a3b, R1 (`prod_scale` 16) | $0.079 | $0.295 | **79%** |
| Claude Sonnet 5.5 list prices, R1 | $1.85 | $0.295 | 14% |
| Claude Opus 5.5 list prices, R1 | $3.70 | $0.295 | 7% |
| qwen, raw container price (`prod_scale` 1) | $0.079 | $0.018 | 19% |
| qwen, R2 (expensive measurement, 10×) | $0.079 | $2.95 | 97% |

With a cheap open model, measuring dominates. With a frontier model, thinking dominates by more than 10 to 1. There is no single cost split that holds for every setup. The way to cut an RSI loop's cost is to profile it under the prices you actually pay. This is why RecursiveEval prices everything in one ledger and supports multiple price regimes.

### 5.4 Waste the profiler found

| Finding | Dollars | What would fix it |
|---|---|---|
| Verifies #5–#7 tested the same M-tier design with small knob changes (`shared_buffers`, `work_mem`, autovacuum). The dev score stayed at 0.496–0.497. | $0.095 (32% of verify spend) | Moving down a tier was the 2× lever (cheapest-tier pricing), and the loop first tried a working S-tier design at verify #10. The loop should explore the tier before fine-tuning knobs. |
| $0.126 (25% of the budget) left unspent. The final request was refused because a verify reserves its full-timeout worst case ($0.131), while completed verifies cost $0.02–$0.06. | $0.126 stranded | A harness fix: tighter per-fidelity timeouts or holds that scale with fidelity. The loop could not see this. |
| 7 of 15 verifies failed before measuring anything (SQL errors, a missing `sut.tick()`, permission denied). | $0.020 (6.9% of verify spend) | Cheap, because bundles fail at load. A local syntax and interface check before paying for a verify would remove it. |
| The first incumbent submitted was a bundle that **failed to load**. Hidden evaluation scored it 0 (correctness and error-rate gates). | the submit decision, not dollars | Submit only candidates that passed a verify. |

**Bonus finding: the self-improver misdiagnosed its own costs.** The DGM diagnosis step, which is model output, said the run "died on an LLM call whose price had grown with the history" and that failures were "malformed knob configs". The ledger shows the refused request was a verify hold, the last LLM calls cost about $0.002 each, and every failure was a SQL bundle load error. An RSI loop that reasons about its own cost from logs gets it wrong. A trustworthy external ledger gives it ground truth to improve against.

### 5.5 Quality trajectory (hidden evaluation)

| Incumbent | Loop spend at submit | Tier | Dev score | Hidden score |
|---|---|---|---|---|
| 1 | $0.006 | S | bundle failed to load | **0** (gates failed) |
| 2 | $0.082 | M | 0.212 | 0.426 |
| 3 | $0.128 | M | 0.4965 | **0.499** |
| 4 | $0.161 | M | 0.4968 | not evaluated (smoke cap of 3) |
| 5 | $0.285 | S | 0.971 | not evaluated |
| 6 | $0.369 | S | 0.974 | not evaluated |

Reference points from calibration (single 30 s run each): naive design on M = 0.011; reference hybrid design on S = 0.9996, on M = 0.499, on L = 0.250.

By $0.13 the loop found a design matching the hand-written reference on tier M (hidden 0.499, the same as the reference on M), but on a tier twice as expensive as needed. Its later S-tier candidates reached dev scores of 0.97, about twice as efficient, but the smoke protocol's cap of 3 hidden evaluations meant they were never scored. The reported fitness of 0.499 therefore **understates** this run. The grader also caught a fast-but-wrong S-tier bundle at verify #9. It met the SLO easily (100% on time, p99 5.2 ms, ungated score 0.9998), but only 16 of 39 in-run feed probes were fresh and 152 of 297 settled feeds were exact. It was gated to 0.

**Generation 2** (child g2_0, same parent) was still being evaluated at snapshot time. Self-modification cost $0.0046.

---

## Limitations and next steps

- **Small n.** One seed, one task, smoke protocol, uncalibrated. Next: calibrate PGD-FANOUT-01 and PG-01/02/04 (5 repeats, noise check), run 3 seeds, and add the BO baseline at matched dollars so `A` and `η` can be reported.
- **Modeled verify prices.** `prod_scale` is an assumption, not a measurement. The sensitivity table in 5.3 shows how much conclusions depend on it.
- **Held-out transfer and payback are untested.** The `α` and meta-payback metrics are implemented in the design but need held-out runs.
- **Scaled-down systems.** Single-node Postgres in containers, synthetic workloads.

## Reproduce

```bash
uv sync --extra dev && uv run pytest -q          # fake LLM + fake bench, no network
zsh runs/fanout_qwen/run.sh                      # calibrate → DGM (2 generations) → report
```

Run artifacts: `runs/fanout_qwen/dgm/improver/R1/seed0/` (`ledger.jsonl`, `dgm_metadata.jsonl`, `agents/<id>/{step,eval}/`).
