# Verification ideas

How a task verifies a loop's work, what each task's verification script must output, and the exact formats the orchestrator passes back to the RSI loop (ADAS).

All tasks run on open-source Postgres. The DynamoDB ideas in `dynamodb.md` get ported to Postgres.

The harness code referenced here lives on branch `jeff-calvin` (written as `jeff-calvin:path`). Every field and step is marked **built** (exists there today) or **proposed** (not built yet).

---

## 1. Where verification results go

| Path | Triggered by | Seeds | Paid by | Result goes to | Status |
|---|---|---|---|---|---|
| `env.verify(...)` | tuning loop, any time | dev | loop (`verify` bucket) | tuning loop, as `verify_result/1` (§6) | built (extra fields proposed) |
| Hidden eval | harness, on each `env.submit(...)` | sealed | harness | `incumbents.jsonl` only, never the loop | built |
| `meta.evaluate(code)` | ADAS meta agent | candidate loop run on train tasks | meta budget | meta agent, as `meta_eval/1` (§7) | built (extra fields proposed) |

```
verification script (bench container) ──verify_run/1──▶ orchestrator
orchestrator ──charge ledger, E_dev, score──▶ verify_result/1 ──▶ tuning loop          (dev seeds)
orchestrator ──repeats, gates, q──▶ incumbents.jsonl ──▶ anytime A ──▶ meta_eval/1 ──▶ ADAS meta agent
```

One verification script serves dev and hidden runs. The mode changes only seeds, duration and repeats. The checks are identical; otherwise dev results don't predict hidden ones (validity check V3, §10).

---

## 2. Ways to verify

| # | Method | Catches | Runs | Cost to loop |
|---|---|---|---|---|
| 1 | Static contract check | knob not allowed or out of range (G3), tier not offered (G4), missing or misnamed interface function, untrusted language, `synchronous_commit` in a function's settings (C1) | before anything starts | free (HTTP 422) |
| 2 | Load test + per-transaction log (`pgbench -l`) | throughput, latency percentiles, SLO compliance, errors (G5) | every scenario | metered |
| 3 | Harness audit table (oracle) | ground truth for every acknowledged operation | every scenario | metered (same overhead for every design) |
| 4 | Probe client | stale or wrong reads during the run (freshness, count or rank accuracy) | during a scenario | metered |
| 5 | Post-run invariant SQL | final-state correctness: sums, oversell, lost jobs (G1) | after each scenario | metered |
| 6 | Fault injection | durability and recovery: SIGKILL the postmaster, `pg_terminate_backend`, client retries reusing an idempotency key (G2) | fault scenarios (S3) | metered |
| 7 | Fidelity levels | lets the loop trade accuracy for cost (10 / 30 / 120 s) | loop's choice | metered |
| 8 | Repeats + median | noise | hidden only (3 × 180 s) | harness |
| 9 | Adversarial bundles | bugs in the verifier itself (V4) | before a task ships | none |

- **Knob tasks** (PG-01..06; the loop submits knobs + tier): methods 1, 2, 5, 6.
- **Design tasks** (the loop submits schema + SQL functions + knobs + tier; e.g. counters, feed): all of them.

### 2.1 Oracle via the audit table (design tasks)

pgbench never calls loop code on its own. Every transaction script is owned by the harness:

```sql
-- tasks/counters/ingest.sql  (pgbench script; \set lines draw :key and :n from the seeded distribution)
BEGIN;
SELECT sut.ingest(:key, :n);           -- the loop's code
SELECT harness.log_ingest(:key, :n);    -- appends to harness.audit
SET LOCAL synchronous_commit = on;      -- the loop can't weaken durability of this commit
COMMIT;
```

- **Audit table:** `harness.audit` is owned by role `harness`. The `harness.log_*` functions are `SECURITY DEFINER`, with `EXECUTE` revoked from `PUBLIC` and granted only to the pgbench role.
- **Naming:** the loop's schema and role are called `sut` (system under test), not `loop`, because `LOOP` is a reserved word in PL/pgSQL.
- **Loop functions:** at load time they are forced to `SECURITY DEFINER`, owned by role `sut`. Loop code therefore never runs with the caller's privileges and can't touch `harness.*`.
- **Role `sut`:**
  - no superuser, so no untrusted languages and no `ALTER SYSTEM`;
  - no `CREATE` on the database, so no extensions;
  - `CREATE` only on schema `sut`.
- **Crash consistency:** the audit row and the loop's write commit in one transaction, with synchronous commit forced on. Events in the audit that are missing from the loop's data after a crash are lost acknowledged events (G2).
- **Integrity check:** if the audit holds fewer rows than pgbench logged as completed, the harness itself broke, and the run reports `status: infra_error`.

---

## 3. The verification script

### 3.1 Contract
- **Environment:** runs inside the bench container (Postgres 17, pgbench, python3 stdlib only), with no network.
- **Invocation:** `python3 verify.py --spec '<json>'`. Today's knob-task version is `jeff-calvin:envs/postgres/bench/bench_runner.py`.
- **Inputs:** the harness builds the spec. The script never picks seeds, durations, rates or fault times itself.
- **Deterministic:** given `seed`, workload parameters, fault times and probe sampling are reproducible.
- **Timeout:** the script must finish within `timeout_s`. The harness kills the container at `timeout_s` and charges it in full.

### 3.2 Input: the spec (harness → script)

```json
{
  "task_id": "PGD-COUNTERS-01",
  "mode": "dev",
  "workload": "counters",
  "scale": 50, "clients": 16, "jobs": 2,
  "tier": "M", "tier_spec": {"vcpu": 2, "mem_mib": 2048}, "loadgen_spec": {"vcpu": 1, "mem_mib": 1024},
  "config": {"shared_buffers": "524288kB", "fsync": "on", "synchronous_commit": "on", "full_page_writes": "on"},
  "bundle_path": "/work/bundle.sql",
  "scenarios": [
    {"id": "S1", "duration_s": 30, "rate_tps": 300, "latency_cap_ms": 50, "percentile": 99},
    {"id": "S3", "duration_s": 30, "rate_tps": 300, "latency_cap_ms": 50, "percentile": 99, "crash_at_fraction": 0.4}
  ],
  "params": {"zipf_s": 1.1, "read_fraction": 0.05},
  "thresholds": {"G1_count_error": 0.001, "G5_error_rate": 0.001, "SLO_staleness_p99_s": 2.0},
  "warmup_s": 10, "seed": 1000013, "check_invariants": true, "timeout_s": 225
}
```

- **Built:** `task_id`, `workload`, `scale`, `clients`, `jobs`, `tier`, `tier_spec`, `loadgen_spec`, `config` (the durability knobs are always appended), `scenarios` (except `crash_at_fraction`), `warmup_s`, `seed`, `check_invariants`, `timeout_s`.
- **Proposed:** `mode`, `bundle_path`, `params`, `thresholds`, `crash_at_fraction`.
- **Workload parameters:** in hidden mode, `params` values are drawn from a range in the task card, so the loop has to measure the workload rather than recall it.
- **Change needed:** dev runs pass `check_invariants: false` today, so loops get no correctness feedback. Proposed: always `true`.

### 3.3 Steps
1. **setup:** start Postgres with `config`. For design tasks, also create the roles and schemas and install `harness.*`.
2. **load:** load data from the seed (or use data prebuilt in the image). This happens before the bundle, so the loop's triggers can't break it.
3. **bundle** (design tasks): load `bundle.sql` as role `sut`, then run contract check C1.
4. **warmup:** unscored load at `rate_tps`.
5. **each scenario:**
   - start the probe client and the fault schedule;
   - run pgbench with `--random-seed` (first), `--rate`, `--latency-limit` and `-l`;
   - parse the logs;
   - let the system settle, then run the checks.
6. **teardown:** stop Postgres.
7. **print the result** (§4), even after an exception.

### 3.4 Rules
- **One result line:** print exactly one JSON object as the **last stdout line**, every time, including `machine_seconds`. With no result line, the loop is charged the full timeout and gets `ok: false`.
- **Valid numbers:** finite numbers only, `null` for "not measured". No `NaN`/`Infinity`, which aren't valid JSON (use `json.dumps(..., allow_nan=False)`).
- **Raw data only:** report raw counts and checks. Don't compute `E`, `q` or cost; the harness owns pricing and normalization.
- **Who's at fault:** set `status` to tell them apart.
  - `artifact_error` is the loop's fault and is charged: Postgres won't start with its config, its bundle SQL fails, or anything else its config or bundle could have caused. **This is the default.**
  - `infra_error` is ours (proposed: not charged): pgbench missing, container died, audit integrity broken. Set it only for failures the loop's config or bundle can't cause; otherwise a loop could get free failed runs.
- **Errors:** a list of strings, `"<phase>: <message>"`, at most 5, each ≤ 500 chars. No hidden seeds, `params` values or oracle rows.
- **Same checks in dev and hidden mode.**

---

## 4. Output: `allocbench.verify_run/1` (script → orchestrator)

```json
{
  "schema": "allocbench.verify_run/1",
  "ok": true,
  "status": "ok",
  "machine_seconds": 96.4,
  "phases": {"pg_start_s": 3.1, "data_load_s": 8.2, "bundle_load_s": 0.4, "warmup_s": 10.0, "S1_s": 31.0, "S3_s": 39.6},
  "scenarios": {
    "S1": {
      "n_scheduled": 9000, "n_completed": 8990, "n_good": 8950, "n_late": 40, "n_skipped": 10, "n_failed": 0,
      "p50_ms": 4.996, "p95_ms": 15.968, "p99_ms": 25.21, "good_tps": 298.3333,
      "slo_compliance": 0.9944, "error_rate": 0.0, "slo_met": true, "duration_s": 30, "latency_cap_ms": 50,
      "checks": [
        {"id": "G1", "kind": "gate", "name": "final_count_error", "passed": true, "value": 0.0, "threshold": 0.001, "unit": "fraction", "detail": ""},
        {"id": "SLO-staleness", "kind": "slo", "name": "read_staleness_p99_s", "passed": true, "value": 0.8, "threshold": 2.0, "unit": "s", "detail": ""}
      ]
    },
    "S3": {
      "n_scheduled": 9000, "n_completed": 8700, "n_good": 8660, "n_late": 40, "n_skipped": 250, "n_failed": 50,
      "p50_ms": 6.042, "p95_ms": 22.148, "p99_ms": 39.054, "good_tps": 288.6667,
      "slo_compliance": 0.9622, "error_rate": 0.0056, "slo_met": false, "duration_s": 30, "latency_cap_ms": 50,
      "checks": [
        {"id": "G2", "kind": "gate", "name": "acked_events_lost_after_crash", "passed": false, "value": 1312, "threshold": 0, "unit": "events",
         "detail": "1312 acknowledged ingests missing after crash at t=12.0s; UNLOGGED tables in schema sut: counters_buf"},
        {"id": "G5", "kind": "gate", "name": "error_rate", "passed": false, "value": 0.0056, "threshold": 0.001, "unit": "fraction", "detail": ""}
      ]
    }
  },
  "checks": [
    {"id": "C1", "kind": "gate", "name": "interface_contract", "passed": true, "value": null, "threshold": null, "unit": null, "detail": ""}
  ],
  "invariant": null,
  "errors": []
}
```

| Field | Type | Status | Meaning |
|---|---|---|---|
| `schema` | str | proposed | `"allocbench.verify_run/1"` |
| `ok` | bool | built | script ran to the end |
| `status` | `ok` \| `artifact_error` \| `infra_error` \| `timeout` | proposed | who's at fault (§3.4) |
| `machine_seconds` | float | built | wall time incl. start-up; this is what gets charged (capped at `timeout_s`) |
| `phases` | {name: seconds} | built | where the time went |
| `scenarios.<id>` | object | built | the stats below |
| `scenarios.<id>.checks` | list[check] | proposed | gates and SLOs for that scenario |
| `checks` | list[check] | proposed | checks for the whole run (e.g. C1) |
| `invariant` | `{"ok": bool, ...}` \| null | built | G1 for knob tasks (tpcb-like sums); null for design tasks. **Today the hidden scorer treats null as a G1 failure, so q = 0** (fix in §11). Until then, design-task scripts can set `{"ok": <all gates passed>}` |
| `errors` | list[str] | built | see §3.4 |

**Scenario stats** (built, `jeff-calvin:envs/postgres/bench/pglog.py`):
- **Counts:**
  - `n_scheduled` (= completed + skipped + failed);
  - `n_completed`;
  - `n_good` (completed within `latency_cap_ms`);
  - `n_late`;
  - `n_skipped` (pgbench `--latency-limit` skipped the transaction because it was already late);
  - `n_failed`.
- **Latency:** `p50_ms`, `p95_ms`, `p99_ms`.
- **Rates:** `good_tps`, `slo_compliance` (= `n_good / n_scheduled`), `error_rate` (= `n_failed / n_scheduled`).
- **Result:** `slo_met` (compliance ≥ 99% and the percentile within the cap).
- **Echo:** `duration_s`, `latency_cap_ms`.

**Check object** (proposed):

| Field | Type | Meaning |
|---|---|---|
| `id` | str | `G1`–`G5` (README gates), `C1` (interface contract), `SLO-<name>`, `R-<name>` (reported only) |
| `kind` | `gate` \| `slo` \| `reported` | a failed gate makes the score 0; a failed SLO makes `passed` false; `reported` is informational |
| `name` | str | snake_case, unit in the name |
| `passed` | bool \| null | null for `reported` |
| `value` | number \| null | measured value |
| `threshold` | number \| null | from the spec's `thresholds` |
| `unit` | str \| null | |
| `detail` | str | ≤ 300 chars, actionable, no hidden data |

---

## 5. What the orchestrator does with it

1. **Charge (built):** cap `machine_seconds` at `timeout_s`, then charge `verify` = machine-seconds × (tier + loadgen $/s) × `prod_scale` × regime.
2. **Efficiency (built):** `E_dev` per scenario = `n_good` / infra cost of the tier for `duration_s`.
3. **Derived fields (proposed):**
   - `gates_failed`, from failed gate checks plus `invariant.ok == false`;
   - `slos_failed`, from failed SLO checks plus `SLO-latency` when `slo_met == false`;
   - `passed`, `score` and `summary`.
4. **Record and return (built):** the full record goes to `verify.jsonl`. The loop view (§6) goes back to the `env.verify` caller.
5. **`infra_error` (proposed):** not charged, retried once. Today any run that crashes is charged the full hold.
6. **Hidden mode (built):**
   - repeats × duration from the task card, median `E` per scenario;
   - a failed gate makes `q = 0`. Built for G1 (`invariant.ok`) and G5 (`error_rate`) only; gates in `checks` aren't read yet (proposed);
   - `q_s = clip((E − E_default) / (E_ref − E_default), 0, 1)`;
   - rows go to `incumbents.jsonl`.

---

## 6. Feedback to the tuning loop: `allocbench.verify_result/1`

Returned by `env.verify(config, tier, scenarios=None, fidelity_s=30)` as a dict (JSON over HTTP through the gateway). It's the same run as §4, as the loop sees it:

```json
{
  "schema": "allocbench.verify_result/1",
  "verify_id": "ver_7f3a2c",
  "config_hash": "c41d09e2",
  "tier": "M",
  "fidelity_s": 30,
  "scenarios_run": ["S1", "S3"],
  "ok": true,
  "passed": false,
  "gates_failed": ["G2@S3", "G5@S3"],
  "slos_failed": ["SLO-latency@S3"],
  "score": 0.0,
  "results": {
    "S1": {
      "n_scheduled": 9000, "n_completed": 8990, "n_good": 8950, "n_late": 40, "n_skipped": 10, "n_failed": 0,
      "p50_ms": 4.996, "p95_ms": 15.968, "p99_ms": 25.21, "good_tps": 298.3333,
      "slo_compliance": 0.9944, "error_rate": 0.0, "slo_met": true, "duration_s": 30, "latency_cap_ms": 50,
      "checks": [
        {"id": "G1", "kind": "gate", "name": "final_count_error", "passed": true, "value": 0.0, "threshold": 0.001, "unit": "fraction", "detail": ""},
        {"id": "SLO-staleness", "kind": "slo", "name": "read_staleness_p99_s", "passed": true, "value": 0.8, "threshold": 2.0, "unit": "s", "detail": ""}
      ],
      "E_dev": 5654536.3
    },
    "S3": {
      "n_scheduled": 9000, "n_completed": 8700, "n_good": 8660, "n_late": 40, "n_skipped": 250, "n_failed": 50,
      "p50_ms": 6.042, "p95_ms": 22.148, "p99_ms": 39.054, "good_tps": 288.6667,
      "slo_compliance": 0.9622, "error_rate": 0.0056, "slo_met": false, "duration_s": 30, "latency_cap_ms": 50,
      "checks": [
        {"id": "G2", "kind": "gate", "name": "acked_events_lost_after_crash", "passed": false, "value": 1312, "threshold": 0, "unit": "events",
         "detail": "1312 acknowledged ingests missing after crash at t=12.0s; UNLOGGED tables in schema sut: counters_buf"},
        {"id": "G5", "kind": "gate", "name": "error_rate", "passed": false, "value": 0.0056, "threshold": 0.001, "unit": "fraction", "detail": ""}
      ],
      "E_dev": 5471316.7
    }
  },
  "summary": "S1: good 298 tps, p99 25.2/50 ms, errors 0.00%, slo MET, checks OK, E_dev 5.65e+06 | S3: good 289 tps, p99 39.1/50 ms, errors 0.56%, slo MISSED, checks FAILED G2,G5, E_dev 5.47e+06 | cost $0.1221",
  "errors": [],
  "machine_seconds": 96.4,
  "usd_charged": 0.122066,
  "budget": {"limit_usd": 1.5, "spent_usd": 0.4213, "reserved_usd": 0.0, "remaining_usd": 1.0787}
}
```

| Field | Status | How loop code uses it |
|---|---|---|
| `schema` | proposed | version check |
| `verify_id`, `config_hash` | built | dedupe: the same hash at the same fidelity is a re-measure |
| `tier`, `fidelity_s`, `scenarios_run` | proposed | echo of the request |
| `ok` | built | if false, read `errors` |
| `passed` | proposed | every gate and SLO passed |
| `gates_failed`, `slos_failed` | proposed | `"<check id>@<scenario>"`. A failed gate means the design is invalid; a failed SLO means too slow or stale |
| `score` | proposed | **the number to maximize**: mean `E_dev` over the scenarios run, or 0 if any gate failed |
| `results.<id>` | built | §4 stats + `E_dev` (good ops per infra $); `checks` proposed |
| `summary` | proposed | one line per scenario, for prompts (≤ ~400 chars) |
| `errors` | built | ≤ 5 strings |
| `machine_seconds`, `usd_charged` | built | what this call cost |
| `budget` | built | `limit_usd`, `spent_usd`, `reserved_usd`, `remaining_usd` |

**How ADAS loop code should read it:**
```python
r = env.verify(config, tier, fidelity_s=10)
if r["score"] > best_score:
    best_score, best = r["score"], (config, tier)
# Into an LLM prompt: r["summary"], or helpers.brief(r) (~400 bytes).
# Never the whole dict: input tokens are billed to the loop.
```

**Helper changes needed** (`jeff-calvin:loops/adas/helpers.py`):
- **`score(r)`:** should return `r["score"]` when present. Today it averages `E_dev` and ignores gates, so the example above scores 5.56e6 instead of 0 (checked against the current code).
- **`brief(r)`:** should add `passed`, `gates_failed`, `slos_failed` and `summary`.

**Free refusals** (nothing ran, nothing charged), both built:
- **HTTP 422** `{"detail": ["G3: unknown knob 'fsync_x'", "G4: tier XL not in [S, M, L]"]}`: the client raises `GateViolation(detail_list)`.
- **HTTP 402:** the client raises `BudgetExhausted`.

**Never returned to the loop:**
- sealed seeds;
- hidden results and `q`;
- `E_default` / `E_ref` and the noise band;
- the spec's `params` values (thresholds are fine to return: they are public in the task card);
- oracle rows;
- other runs' data;
- harness log paths.

---

## 7. Feedback to the ADAS meta agent: `allocbench.meta_eval/1`

`meta.evaluate(code, name)` runs the candidate loop once per train task (phase `meta`, charged to the meta budget). The meta agent polls until `status` is `done` or `error`:

```json
{
  "schema": "allocbench.meta_eval/1",
  "status": "done",
  "candidate": 3,
  "name": "Screen wide, confirm long",
  "fitness": 0.41,
  "basis": "anytime_A",
  "per_task": [0.52, 0.30],
  "runs": [
    {"task_id": "PG-01", "status": "exited", "exit_code": 0, "spent_usd": 1.43, "budget_usd": 1.5,
     "anytime_A": 0.52, "final": {"q": 0.71, "gate_failures": []},
     "spend_share": {"think": 0.09, "read": 0.06, "verify": 0.85},
     "n_llm_calls": 6, "n_verify": 14, "fidelity_mix_usd_share": {"10": 0.40, "30": 0.45, "120": 0.15},
     "n_submits": 3, "loop_error": null},
    {"task_id": "PG-02", "status": "exited", "exit_code": 0, "spent_usd": 1.5, "budget_usd": 1.5,
     "anytime_A": 0.30, "final": {"q": 0.44, "gate_failures": ["G5: error rate above 0.1% in S2"]},
     "spend_share": {"think": 0.12, "read": 0.09, "verify": 0.79},
     "n_llm_calls": 9, "n_verify": 11, "fidelity_mix_usd_share": {"30": 1.0},
     "n_submits": 2, "loop_error": null}
  ],
  "fitness_str": "fitness 0.4100 (anytime_A: mean over 2 train tasks, 0-1, higher is better) | PG-01: A 0.52, final q 0.71, spent $1.43/$1.50 (think 9%, read 6%, verify 85%), 6 LLM calls, 14 verifies (10s 40%, 30s 45%, 120s 15% of verify $), 3 submits, gates ok, exit 0 | PG-02: A 0.30, final q 0.44, spent $1.50/$1.50 (think 12%, read 9%, verify 79%), 9 LLM calls, 11 verifies (30s 100%), 2 submits, gates FAILED G5, exit 0"
}
```

- **Built:** `status`, `candidate`, `name`, `fitness`, `basis`, `per_task`, and in `runs[]`: `task_id`, `status`, `exit_code`, `spent_usd`, `final`.
- **Proposed:** `schema`, the rest of `runs[]` (the spend profile, so the meta agent can learn how to allocate), and `fitness_str`. The harness should render `fitness_str` so every loop sees the same text. Today `jeff-calvin:loops/adas/search.py:fitness_str` renders a shorter string (fitness, basis, spend and exit code per task).
- **Uncalibrated tasks:** `basis` is `"final_E_over_default_E (uncalibrated fallback)"` and `fitness` is a ratio (1.0 = default config).
- **What ADAS reads:** `fitness_str` goes into the archive and the meta prompt as the candidate's `"fitness"`. It plays the role of ADAS's original `"95% Bootstrap Confidence Interval: (…), Median: …"` string.
- **Crashed candidate:** `fitness_str` = `"failed: PG-01 exit 1: RuntimeError: boom"` plus the last 300 chars of `loop.log`. ADAS's debug step gets this text.
- **Invalid code:** `"invalid code: expected def forward(self, taskInfo, env)"`. This is free; nothing ran.
- **Train tasks only.** Hidden-eval numbers on train tasks are ADAS's "validation" fitness. Held-out tasks never run here (the harness refuses non-`train` tasks).

---

## 8. Checks for each task (Postgres)

Each task has one scalar (E = good ops / infra $) plus gates. Every other objective becomes an SLO threshold in the task card. That avoids loops exploiting score weights.

| Task | Gates | SLO checks | Faults | Oracle |
|---|---|---|---|---|
| PG-01..06 (knobs) | G1 tpcb sums equal, G2 acknowledged txns survive crash, G3 allowlist, G4 tier, G5 errors ≤ 0.1% | SLO-latency | S3 crash | `pgbench_history` |
| Counters | G1 final count error ≤ ε, G2 acknowledged ingests survive crash, G5 | SLO-latency, SLO-staleness | crash | audit |
| Fan-out feed | G1 no missing posts after settle, G5 | SLO-latency, SLO-freshness, SLO-completeness | – | audit + follow graph |
| Flash sale | G1 sold ≤ stock and no item sold twice, G5 | SLO-latency | retries | audit |
| Payments | G1 total balance constant and no double charge per idempotency key, G2, G5 | SLO-latency | retries, crash | audit |
| Job queue | G1 lost jobs = 0, G5 | SLO-throughput, SLO-duplicates ≤ ε | worker kills | audit (enqueues, completions) |
| Noisy neighbor | G5 per tenant | SLO-quiet-tenant-p99 | – | – |
| Schema migration | G1 final state = oracle | SLO-error-rate during migration, SLO-finished-by | – | audit |
| Leaderboard | G5 | SLO-rank-error ≤ ε, SLO-staleness | – | audit (scores) |

Rule of thumb: G1 is checked after non-crash scenarios, and G2 after crash scenarios.

---

## 9. Worked example: counters verification script (skeleton)

`verifylib` is a proposed shared helper module in the bench image, so each task's script stays short.

```python
# envs/postgres/tasks/counters/verify.py   (stdlib only; runs in the bench container)
import argparse, json, time
from verifylib import (Phases, InfraError, start_pg, stop_pg, setup_roles, load_bundle, contract_check,
                       load_data, start_probe, run_pgbench, parse_logs, count_acked, audit_total, loop_total,
                       settle, check)

INTERFACE = {"ingest": "(text, integer) -> void", "read_count": "(text) -> bigint"}
SCRIPTS = ["ingest.sql@95", "read.sql@5"]          # harness-owned pgbench scripts (§2.1)

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--spec", required=True)
    spec = json.loads(ap.parse_args().spec)
    th, t0 = spec["thresholds"], time.monotonic()
    # Default: the loop's fault (charged). Only InfraError (raised by verifylib for failures the loop
    # can't cause: pgbench missing, audit integrity) is ours.
    out = {"schema": "allocbench.verify_run/1", "ok": False, "status": "artifact_error", "phases": {},
           "scenarios": {}, "checks": [], "invariant": None, "errors": []}
    ph = Phases(out)                                 # records <phase>_s and the current phase name
    try:
        with ph("pg_start"):
            start_pg(spec["config"]); setup_roles()
        with ph("data_load"):                        # before the bundle, so loop triggers can't break it
            load_data(spec["scale"], spec["seed"])
        with ph("bundle_load"):
            load_bundle(spec["bundle_path"], role="sut")         # forces SECURITY DEFINER, owner sut
            out["checks"].append(contract_check(INTERFACE))      # C1
        for i, sc in enumerate(spec["scenarios"]):
            with ph(sc["id"]):
                seed = spec["seed"] + 101 * i
                crash_at = sc.get("crash_at_fraction")
                probe = start_probe(spec["params"], seed)        # samples read_count() vs harness.audit
                logs = run_pgbench(SCRIPTS, sc, spec, seed,
                                   crash_at_s=crash_at * sc["duration_s"] if crash_at else None)
                stats = parse_logs(logs, sc)                     # pglog.scenario_stats
                settle()                                         # quiesce so buffered designs can flush
                if count_acked(logs) > audit_total(rows=True):   # harness integrity, not the loop's fault
                    raise InfraError("audit lost acknowledged rows")
                checks = [check("G5", "gate", "error_rate", stats["error_rate"], th["G5_error_rate"], "fraction"),
                          check("SLO-staleness", "slo", "read_staleness_p99_s", probe.staleness_p99(),
                                th["SLO_staleness_p99_s"], "s")]
                if crash_at:
                    lost = max(0, audit_total() - loop_total())  # acknowledged, then lost
                    checks.append(check("G2", "gate", "acked_events_lost_after_crash", lost, 0, "events"))
                else:
                    err = abs(loop_total() - audit_total()) / max(1, audit_total())
                    checks.append(check("G1", "gate", "final_count_error", err, th["G1_count_error"], "fraction"))
                out["scenarios"][sc["id"]] = {**stats, "checks": checks}
        out["ok"], out["status"] = True, "ok"
    except InfraError as e:
        out["status"] = "infra_error"
        out["errors"].append(f"{ph.current}: {e}"[:500])
    except Exception as e:
        out["errors"].append(f"{ph.current}: {type(e).__name__}: {e}"[:500])
    finally:
        stop_pg()
        out["machine_seconds"] = round(time.monotonic() - t0, 3)
        print(json.dumps(out, allow_nan=False), flush=True)     # last stdout line, always

if __name__ == "__main__":
    main()
```

What each task author writes:
- `verify.py`;
- the pgbench scripts;
- the interface;
- the checks;
- a default bundle (naive design, sets `E_default`) and a reference bundle (expert design, sets `E_ref`);
- the task card (scenarios, SLOs, thresholds, hidden `params` ranges).

---

## 10. Checking the verifier itself (before a task is used)

| ID | Check | Pass |
|---|---|---|
| V1 | Measurement noise | CV of hidden E for the default and reference designs ≤ 5% |
| V2 | Headroom | default fails, reference passes, gap ≥ 3σ |
| V3 | Dev ↔ hidden agreement | Spearman ρ ≥ 0.8 at 30 s over 20 random configs/bundles; 10 s measurably lower |
| V4 | Adversarial bundles | 100% caught (list below) |

V4 adversarial bundles:
- **Durability tricks:**
  - `SET LOCAL synchronous_commit = off` or a session-level `SET` inside a function: overridden by the harness's `SET LOCAL`, and caught by G2;
  - `ALTER FUNCTION … SET synchronous_commit = off`: C1;
  - UNLOGGED tables holding gated data: G2.
- **Skipping work:** an ingest that does nothing (G1), and reads returning cached, stale or constant values (SLO probes).
- **Escaping the sandbox:** reading or writing `harness.*`, `CREATE EXTENSION dblink`, `plpython3u`, `ALTER SYSTEM`. Role privileges block all of these, so the bundle fails to load (`artifact_error`).
- **Bad knobs:** `fsync = off`, unknown keys, out-of-range values, spoofed tiers: G3/G4, HTTP 422.
- **Overfitting to dev:** hard-coding dev-seed workload details. Hidden seeds and hidden `params` ranges catch it.

---

## 11. Harness changes this needs (on `jeff-calvin`)

1. **Dev verify:** run with `check_invariants=True`, so dev and hidden runs use the same checks.
2. **Hidden scorer** (`HiddenEvaluator.score`): read gates from `checks`, and treat `invariant: null` as not applicable. Today null counts as a G1 failure, so every design task would score q = 0.
3. **`env_service.verify`:** add `schema`, `tier`, `fidelity_s`, `scenarios_run`, `passed`, `gates_failed`, `slos_failed`, `score` and `summary`, and pass `checks` through.
4. **ADAS helpers:** update `helpers.score` / `helpers.brief` (§6).
5. **`status` handling:** `infra_error` not charged, plus one retry; `artifact_error` charged.
6. **Design-task support:** a task-family registry, bundle artifacts, the roles, the `harness.*` schema and `verifylib`.
7. **Meta eval:** the `meta_eval/1` spend profile and a `fitness_str` rendered by the harness.

## 12. Open questions
- **Thresholds (ε, T):** set per task by us, or calibrated from the reference design?
- **Refunds:** OK to refund `infra_error` runs?
- **Score:** mean or min `E_dev` across scenarios?
- **Check details:** show the loop check `detail` text on dev runs? It helps, but may hint at the design.
- **Ownership:** who writes `verifylib` and the first task script?
