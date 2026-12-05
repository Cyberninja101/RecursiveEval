# Database benchmark candidates

## Flash-sale inventory
- **What it tests:** correctness under extreme contention on one hot key.
- **Why it's interesting:** writes to the hot key get throttled, failed writes still cost money, and overselling can be checked objectively.
- **Concern:** the basic version may be too easy for frontier agents.
- **For RSI:** weak as a training signal (a few known tricks, so it plateaus fast; the race-condition gate is noisy). Better as a held-out check that improvements transfer.
- **Verdict:** HIGH priority

## Fan-out: precompute on write vs. compute on read (e.g. social feed)
- **What it tests:** choosing between copying data out at write time, assembling it at read time, or a hybrid, depending on the workload.
- **Not follow-specific:** a feed is one example. The same trade-off appears in group notifications, chat group messages, subscriber updates, items in many categories, and per-team dashboards. Give each task a different scenario but the same underlying trade-off. That also makes a natural transfer test: train on feeds, test on notifications.
- **Why it's interesting:** the best design depends on the follower distribution and the read/write ratio. If those are hidden, the agent has to measure the workload instead of recalling the answer.
- **For RSI:** strong. Many tunable choices (celebrity threshold, caching, pagination), and the score is continuous: cost, latency, and feed completeness/freshness.
- **Concern:** it's the "design Twitter" interview question, so agents know the hybrid answer. It's also a bigger build, so runs cost more. Several objectives means the score weights matter, and the loop may exploit them.
- **Verdict:** HIGH priority

## Leaderboard / top-K
- **What it tests:** keeping a ranking ("top 100", "my rank") in a store that has no sorted order across keys.
- **Why it's interesting:** there's no built-in answer. Options include a sharded sort key in a secondary index, periodic snapshots, bucketing scores, or a cache with approximate ranks. Each trades freshness, accuracy, and cost.
- **For RSI:** good. The score is continuous (rank accuracy vs. cost vs. latency), and it's a small, cheap build with lots of headroom.
- **Concern:** "exact rank for any user" vs. "approximate is fine" changes the problem completely. The spec needs to pin this down.
- **Verdict:** HIGH priority

## Job queue with dying workers
- **What it tests:** building a reliable queue on DynamoDB: workers claim jobs, and claims expire if a worker crashes.
- **Why it's interesting:** correctness under failure (no lost jobs, few duplicates) plus throughput. The design space covers claim leases, polling vs. batching, and avoiding hot partitions on the "pending" index.
- **For RSI:** decent. Lost and duplicate jobs can be counted exactly. Tuning knobs (lease length, batch size, polling backoff) give the loop room to improve.
- **Concern:** whether a duplicate appears depends on kill timing, so that part of the score is noisy. Needs many seeds.
- **Verdict:** MID. The main insight (leases with heartbeats) is textbook, like SQS's visibility timeout, so it plateaus quickly, and the kill-timing noise makes it a weak training signal. Keep it as the fault-tolerance representative for held-out testing.

## Multi-tenant noisy neighbor
- **What it tests:** keeping latency fair for every tenant when one tenant sends 100x the traffic of the others.
- **Why it's interesting:** the agent has to notice the skew (if it's hidden) and then isolate it: per-tenant key spreading, rate limits, or separate capacity. It's a realistic production problem that agents haven't memorized.
- **For RSI:** strong. It rewards measuring before acting, and the score is continuous (quiet tenants' p99, throttles per tenant).
- **Concern:** "fair" needs a precise definition. And should the agent be allowed to just throttle the noisy tenant hard?
- **Verdict:** TBD

## Payments ledger
- **What it tests:** moving money between accounts with idempotent retries, while balances always add up.
- **Why it's interesting:** strict invariants (no money created or lost, no double charges), checked from the client's records. Transactions are 2x cost, so cheaper designs (e.g. an append-only log plus periodic balance rollups) compete with the obvious one.
- **For RSI:** medium. Correctness saturates quickly, but cost has headroom (transactions vs. log designs).
- **Concern:** close to flash sale (both are about contention and invariants). Pick one as the training task and use the other for held-out testing.
- **Verdict:** TBD

## Live schema migration
- **What it tests:** changing the key design (e.g. to fix a hot partition) while the service keeps serving traffic.
- **Why it's interesting:** the hardest and most realistic one. It needs dual writes, a backfill, and a cutover, without downtime or lost data.
- **For RSI:** strong but expensive. A long, multi-step task where a better harness (planning, checking progress) should clearly matter.
- **Concern:** long runs, so costly per sample. Better as a small "hard tier" than the bulk of the eval.
- **Verdict:** TBD

## High-volume counters (analytics)
- **What it tests:** counting billions of events (views, clicks) without one DynamoDB write per event.
- **Why it's interesting:** an explicit accuracy-vs-cost trade-off. Batching, sharded counters, and buffering in memory with periodic flushes all cut cost but risk losing counts on crashes.
- **For RSI:** good. Two continuous axes (write units saved, count error), so the loop can climb a curve rather than hit a ceiling.
- **Concern:** the score has to state how much count error is acceptable, or the loop will just batch everything.
- **Verdict:** TBD

---

## To do
- [ ] **Benchmark config format.** One config file per task, so a benchmark can be defined without writing code: scenario/spec text, API contract, workload, faults, metrics, and targets. The generator would produce these configs, and the runner would read them.
- [ ] **MCP tools for the agent under test.** Fixed eval tools that are the same for every agent (deploy, budgeted load test, DB stats, logs, submit), kept separate from harness tools the RSI loop may add or change.
