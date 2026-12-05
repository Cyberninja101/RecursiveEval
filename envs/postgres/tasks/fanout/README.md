# PGD-FANOUT-01: fan-out design task

The first "design task": the loop submits a SQL bundle (plus knobs and a tier) instead of knobs
alone. The agent-facing spec is [TASK.md](TASK.md). The task card is `tasks/postgres/PGD-FANOUT-01.yaml`.

## Files

| File | Role |
|---|---|
| `setup.sql` | Roles `sut` (candidate) and `bench` (load + probe), schemas `app` / `sut` / `harness`, oracle functions |
| `seed.sql` | Deterministic follow graph (Pareto following counts, power-law popularity, hidden id scramble) and post history |
| `finalize.sql` | Forces candidate routines to `SECURITY DEFINER` with a fixed `search_path`, then checks the interface (gate C1) |
| `post.sql`, `feed.sql`, `tick.sql` | Harness-owned pgbench scripts |
| `verify.py` | Verifier: setup → seed → bundle → scenarios → grading. Emits `allocbench.verify_run/1` |
| `bundles/naive.sql` | Default design (join on read). Sets `E_default` |
| `bundles/reference.sql` | Hybrid design (inbox for normal authors, pull for celebrities). Sets `E_ref` |

## Run locally

```bash
python3 -m envs.postgres.local_runner --spec envs/postgres/local_bench/fanout_smoke_naive.json
python3 -m envs.postgres.local_runner --spec envs/postgres/local_bench/fanout_smoke_reference.json
```

## Grading

- **Score:** `E = n_good / infra $`. Posts and feed reads both count. Ticks and probes are not scored.
- **Gates** (any failure sets `invariant.ok = false`, so hidden `q = 0`):
  - `feed_items_invalid`: wrong, duplicate or misordered ids in any probed or settled feed
  - `settled_posts_missing`: feeds must be exact after the settle period
  - `fresh_probe_fraction`: ≥ 98% of in-run probes must hold every qualifying post older than `freshness_s`
  - `error_rate`: at most 0.1%
- **Probes** connect as `bench` with application name `pgbench` and send the exact feed statement
  the load uses, so the candidate cannot serve graders differently from load (see residual risks).

## First calibration (2026-12-05, Docker Desktop, tier S, 600 tps, 30 s, dev params, seed 7)

| Bundle | Good txns | p99 | SLO | Bundle load |
|---|---|---|---|---|
| naive | 145 / 18,000 | 1,225 ms | missed (CPU saturated) | 0.3 s |
| reference | 17,750 / 18,000 | 10.4 ms | met (99.0%) | 3.4 s |

These are single runs. Calibration per the README (5 repeats each, noise check V1, then freezing
`E_default`/`E_ref`) is still to do. The reference only just meets 99% compliance, so the rate or
cap may need loosening.

**Known gap: hybrid vs. push-everything barely separates yet.** `bundles/push_all.sql` (copy every
post to every follower, no celebrity exception) scores q = 1.00 on dev params and 0.98 with the
largest hidden celebrity settings (`followee_alpha` 3.0, `celeb_post_permille` 300). Pushing does
hurt posts (post p99 97 ms vs. 18 ms), but posts are only 15% of traffic, so E barely moves. With
10k users the biggest celebrity has under 10k followers. To make the celebrity trade-off count:
a bigger graph (50k–100k users), a lower read fraction, or a per-operation SLO on posts.

Adversarial bundles tried, all caught: empty feeds (settled + freshness gates), fabricated ids
(all G1 gates), posts delayed ~4 s behind a tick (freshness gate, 64% fresh), and a psql `\!` shell
escape (fails to load as a syntax error).

## Still needed in the harness (`jeff-calvin`)

1. **Bundle candidates:** `env.verify` / `env.submit` accept `bundle_sql`. `family.bench_spec`
   writes it to a file and passes `bundle_path`, `params`, `thresholds`, `settle_s` and the
   scenario's `freshness_s`.
2. **Hidden params:** `public_task_view` must strip `hidden_params`. Hidden runs draw each value
   from its range using the sealed seed.
3. **Loop prompts:** `loops/adas/prompts.py` and the seed loops are knob-only. Design tasks need
   the interface and `TASK.md` in the task info, and a `bundle` output field.
4. **Backend:** use `envs/postgres/local_runner.py` (separate DB and load containers) as the
   Docker bench for design tasks. Jeff's single-container `bench_runner.py` doesn't load bundles.

## Residual risks

- The probe is one persistent session; pgbench clients are 16. A candidate that fingerprints
  backends by their mix of calls could in principle tell them apart.
- The load generator, probe and verifier share one 1-vCPU container. Check that it isn't the
  bottleneck at higher rates (preflight in the integration plan).
