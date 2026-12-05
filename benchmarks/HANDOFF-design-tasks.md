# Handoff: design tasks (fan-out, multi-tenant) → harness

For Jeff. Branch `zenny-ron` adds two Postgres **design tasks**, where the loop submits code
rather than knobs alone, plus a local leaderboard. Both tasks run end to end on Zen's local
Docker runner. They can't be run by loops yet, because the harness (`jeff-calvin`) only
accepts `{config, tier}`. This doc lists everything the harness needs, against your current code.

## What's on the branch

| Path | What |
|---|---|
| `tasks/postgres/PGD-FANOUT-01.yaml` | Fan-out task card (your format + `candidate`, `params`, `hidden_params`, `thresholds`, `settle_s`) |
| `tasks/postgres/PGD-TENANT-01.yaml` | Multi-tenant task card (same additions) |
| `envs/postgres/tasks/fanout/` | Fan-out package: SQL setup/seed/finalize, pgbench scripts, `verify.py`, bundles, `TASK.md` (agent-facing), `README.md` |
| `envs/postgres/tasks/multitenant/` | Multi-tenant package: `proxy.py`, `policy_host.py` (sandbox), `client.py`, `verify.py`, policies, `TASK.md`, `README.md` |
| `envs/postgres/local_runner.py` | Zen's runner, extended: `workload` `fanout` (needs `bundle_path`) and `multitenant` (needs `policy_path`, starts a proxy container) |
| `envs/postgres/local_bench/` | Verifier image (now includes `tasks/`), `Dockerfile.proxy`, smoke specs |
| `analysis/` | `run_local.py` (suite runner), `leaderboard.py`, `suites/dev.json`, `README.md` |

Quick check that it works on your machine (Docker running):

```bash
python3 -m envs.postgres.local_runner --spec envs/postgres/local_bench/fanout_smoke_reference.json
python3 -m envs.postgres.local_runner --spec envs/postgres/local_bench/tenant_smoke_reference.json
```

## The two candidate types

| Task | `candidate.kind` | Loop submits | Size cap |
|---|---|---|---|
| PGD-FANOUT-01 | `sql_bundle` | `bundle_sql` (text) + `config` + `tier` | 120,000 bytes |
| PGD-TENANT-01 | `scheduling_policy` | `policy_py` (text) + `config` + `tier` | 200,000 bytes |

`config` and `tier` are validated exactly as today (`family.check_gates`). Interfaces and rules
for the agent are in each task's `TASK.md`. Give that file to the loop verbatim.

## Changes needed on `jeff-calvin`

### 1. Gateway, client, env service: accept the new field
- `harness/client.py` `Env.verify(...)` / `Env.submit(...)`: add optional `bundle_sql=None`,
  `policy_py=None`, and include them in the POST body.
- `harness/env_service.py` `EnvService.verify` / `submit`: read the field required by the task's
  `candidate.kind`. Reject (422, free) if it's missing, if it's the wrong kind, or if it's over the cap.
  Write it to a per-verification file under the run dir and pass the path in the spec.
- `config_hash` should include a hash of the bundle/policy text, or re-measure dedup in
  `summary.verify_diagnostics` will treat different code with the same knobs as one config.
- `submit` must store the code with the incumbent so the hidden eval runs the same code.

### 2. `envs/postgres/family.py` `bench_spec`: pass the design-task fields
The runner expects these spec keys in addition to today's:

| Key | Source | Notes |
|---|---|---|
| `workload` | task card | `fanout` or `multitenant` |
| `bundle_path` / `policy_path` | file written in step 1 | absolute path on the runner host |
| `params` | task card `params` (dev) or sampled `hidden_params` (hidden) | see step 3 |
| `thresholds` | task card | gates read these |
| `settle_s` | task card (fan-out) | default 5 |
| `scenarios[].freshness_s` | `slo.S1.freshness_s` (fan-out) | `scenario_params` currently drops it |

`estimate_seconds` (budget hold and timeout) needs per-family overhead. Fan-out adds data load
(~2 s), bundle load (~0.3–3.5 s for the baselines, unbounded for agents), warm-up, and settle +
grading (~10 s). Multi-tenant adds data load (~5 s) and proxy start (~2 s). A flat +60 s for
design tasks is safe for now.

### 3. Hidden params: strip from the loop, sample for sealed runs
- `family.public_task_view` must `pop("hidden_params")` (and keep `reference`/`noise_band_q`
  stripped as today). Otherwise the loop sees the hidden ranges.
- In hidden mode, draw each `hidden_params` entry from the sealed seed (`family.hidden_seed`):
  `[lo, hi]` numbers → uniform (ints stay ints), lists of strings → choice. Merge over `params`.
  Dev mode uses `params` only.

### 4. Backend: use the local runner for design tasks
`envs/postgres/local_runner.py:LocalDockerBench.run(spec)` has the same `run(spec) -> dict`
shape as your `DockerBench`. It runs Postgres, the verifier and (multi-tenant) the proxy in
separate containers with enforced limits. Your single-container `bench_runner.py` doesn't load
bundles or start the proxy. Route `workload in {fanout, multitenant}` to `LocalDockerBench`.
(Modal: not ported; the multi-tenant task needs three containers on one private network.)

### 5. Results and scoring: already compatible
- Result shape is `allocbench.verify_run/1` (see `benchmarks/verification_ideas.md`):
  `ok`, `status` (`ok` | `artifact_error` | `infra_error` | `timeout`), `machine_seconds`, `phases`,
  `scenarios.<id>` with `n_good`, `duration_s`, `error_rate`, `p99_ms`, ..., and `checks`.
- `HiddenEvaluator.score` works unchanged: both verifiers set `invariant = {"ok": <all gates passed>}`,
  and `scenarios.S1.error_rate` is present. `family.efficiency` works unchanged (`n_good`, `duration_s`).
- Charge `artifact_error` (bad bundle/policy); don't charge `infra_error` (proposal in
  `verification_ideas.md` §5).
- Extra per-task fields the loop may find useful in `verify_result`: fan-out `by_script.{post,feed}`,
  `probe`, `settled`; multi-tenant `by_tenant`, `by_op`, `noisy`, `proxy`, plus top-level `policy_log`
  (the policy's own stderr, for debugging). Strip `noisy.mode` and `noisy.tenant` from what the loop
  sees in hidden-param tasks, or they leak the answer.

### 6. ADAS prompts and seed loops
`loops/adas/prompts.py` and `tuner_archive.py` assume the answer is `{tier, config}`. For design tasks:
- Put the task's `TASK.md` into `taskInfo` (or let `env.task()` return it).
- The proposer's output fields become `['thinking', 'tier', 'config', 'bundle']` (or `'policy'`),
  and `env.verify(cfg, t, bundle_sql=...)`.
- Seed archive: the default bundle/policy (naive) is a reasonable first incumbent.
- `helpers.score(r)` should return 0 when any gate failed. Today it averages `E_dev` and ignores
  gates (noted in `verification_ideas.md` §6).

## Leaderboard

`python3 -m analysis.leaderboard` writes `results/leaderboard.html` and `.csv`. It reads:
- local trials in `results/local/**` (from `analysis/run_local.py`), scored as E and q against the
  task's default and reference candidates;
- your runs, `runs/<loop>/<task>/<regime>/seed<k>/summary.json`: anytime A, final q, spend split.
  It reads `loop`, `regime`, `seed` from the summary if present, otherwise from the path. Adding
  them to `summarize(..., meta=...)` would make the table more robust.

## Status and known issues

| | State |
|---|---|
| Fan-out | Works; gates tested against 4 cheats. **Gap:** a push-everything design scores q ≈ 0.98–1.0, so the celebrity trade-off doesn't count yet (fix options in `envs/postgres/tasks/fanout/README.md`). |
| Multi-tenant | Works; FCFS fails all three noisy modes, the reference passes all three, round-robin passes only flood. Sandbox tested against a hostile policy. |
| Calibration | Single runs on Docker Desktop only. Repeats (V1 noise), dev ↔ hidden agreement (V3), and freezing `E_default`/`E_ref` are still to do. |
| Security fix worth knowing | `psql -c` runs a string starting with `\` as a meta-command (`\!` = shell). Fan-out prefixes the bundle with a comment so it always goes to the server. Keep that if bundles are ever loaded another way. |

Questions: Ronald (task design), Zen (runner).
