# RecursiveEval Postgres environment integration plan

This plan defines the local benchmark runtime that connects Ronald and Calvin’s task definitions to Jeff’s agent container. The deliverable is one reusable environment that runs a clean Postgres trial, measures it, grades it, and records what the optimizer spent. The same environment serves ordinary agents, classical search, and recursively improved optimizers.

## Scope and current starting point

- Run on local Docker with open-source Postgres. Docker Desktop is suitable for development. Use one fixed runner for a scored comparison and identify that runner in the results.
- Jeff’s `jeff-calvin` branch at `6fbdabd` contains a Python harness, FastAPI gateway, CLI, budget ledger, Docker backend, Postgres runner, and training-only improver routes. The existing combined Postgres and `pgbench` image passed a small local steady-and-burst smoke test. Separate resource limits, the local agent container launcher, and the task adapter are implementation work.
- Ronald’s task config format is still in progress. The field names `name`, `family`, `metrics`, `faults`, and `targets` below reflect his current direction. The examples in this plan propose a normalized interface for the runtime. Confirm Ronald’s actual field names and adapt them in one place.
- The first path through the system accepts Postgres settings and a resource tier. Task authors decide which later tasks require additional submission types. The environment can grow through explicit adapters when those tasks arrive.

## Architecture

```mermaid
flowchart TD
    C["Team CLI"] --> H["Trusted harness<br/>orchestrator, gateway, budget ledger"]
    T["Ronald and Calvin<br/>task config, fixtures, scorer"] --> H
    A["Jeff's agent or improver container"] <-->|"Task, verify, submit, meta routes"| H
    H -->|"Metered calls"| M["Model provider or local endpoint"]
    H -->|"Create, reset, grade, clean up"| V["Benchmark container<br/>workload driver and task checks"]
    H -->|"Apply allowed configuration and limits"| P["Pinned Postgres container"]
    V <-->|"Benchmark requests and verification queries"| P
    V -->|"Raw observations and task score"| H
    H --> R["Run artifacts<br/>ledger, trial summaries, sealed results"]
    R --> L["Static report and leaderboard"]
```

| Component | V0 stack | Responsibility |
| --- | --- | --- |
| Trusted harness | Python, existing FastAPI and Uvicorn, existing `allocbench` CLI | Resolve task revisions, mint run keys, validate candidates, control Docker, enforce budgets, schedule hidden grades, write artifacts. |
| Agent container | Jeff’s image and existing harness client | Read the public task, make metered model calls, propose candidates, and choose what to submit. |
| Benchmark container | Thin Python runner, PostgreSQL client tools, `pgbench` where a task uses it, and approved task drivers | Send the workload, capture client observations, run checks and scoring, and emit a versioned result. |
| Postgres container | Pinned PostgreSQL 17 image and a fresh per-trial data volume | Run the system under test with the selected database settings and enforced CPU and memory limits. |
| Storage and report | JSON and JSONL on the runner, static HTML or CSV | Hold the evidence for runs and make results easy to compare without restarting any containers. |

Use Compose for the shared harness services and network definitions. Have the trusted harness start sibling trial containers through Docker for each verification. In the local Compose deployment, mount the Docker socket only into the trusted harness service. A socket mount grants control of the Docker host. The agent, verifier, and Postgres containers receive scoped runtime access only. Put the agent and gateway on an internal network, give the gateway a separate route to the model endpoint, and put each verifier and database on their own private trial network. Keep task fixtures, admin credentials, model credentials, and sealed inputs on the trusted side. Use named trial volumes or copy artifacts through the Docker API so paths resolve correctly when the daemon launches sibling containers.

## Ronald and Calvin’s task contract

Ronald’s config remains the task authoring interface. Add a loader that validates it and translates it into an internal `TaskSpec`. Start by mapping one real config once Ronald has it. Keep dialect-specific mapping in the loader so the runner and Jeff’s client can rely on stable fields.

| Field | What the environment needs |
| --- | --- |
| Identity | A stable task ID, human name, family, schema version, and task revision. A change to a target, scorer, fixture, or offered workload produces a new revision for comparisons. |
| Setup and workload | A seed dataset or reset hook, a workload driver, measurement phases, offered load, and a finite trial deadline. |
| Candidate | An allowed submission type, approved settings and bounds, and the resource tiers the harness may provision. |
| Metrics | Named observations with units and scope. Scope can identify an operation, scenario, or phase. The harness records standard timing and resource measurements and preserves task-specific fields. |
| Faults | Optional named events with a target, a trigger, and recovery or observation window. The harness applies approved lifecycle faults to trial resources. Tasks can supply failures inside their own workload where appropriate. |
| Targets | Correctness gates, latency and goodput thresholds, error limits, and recovery limits when relevant. Thresholds are frozen for each scored task revision. |
| Score | A scorer entry point or declared scoring rule, score version, direction, and valid range. The result includes the numeric score, gate outcomes, and metric evidence. |
| Splits | Public development inputs, sealed evaluation inputs, and a task-level train or held-out designation for RSI. |

An illustrative package looks like this. The exact config shape can follow Ronald’s existing parser.

```text
tasks/postgres/<task-id>/
  task.yaml           # Public task metadata and references
  seed.sql            # Reproducible fixtures, when the task uses SQL seeding
  workload.py         # Driver, or a reference to a shared driver
  check.py            # Correctness oracle, or a reference to shared checks
  score.py            # Optional trusted scorer when targets alone are insufficient
```

```yaml
schema_version: 1
id: example-postgres
name: Example Postgres workload
family: postgres
revision: 1
candidate:
  kind: postgres_config
  tiers: [S, M]
workload:
  driver: example_driver
  fixture: example_fixture
  warmup_s: 5
  measure_s: 30
metrics: [p99_ms, goodput_tps, error_fraction]
faults: []
targets:
  correctness: required
  p99_ms_max: 50
  goodput_tps_min: 100
  error_fraction_max: 0.001
score:
  adapter: example_score
  version: 1
  higher_is_better: true
split: train
calibrated: false
```

Example thresholds are placeholders. Keep the public task contract rich enough for an agent to work, including allowed candidates, resource tiers, deadlines, and target definitions. Keep the sealed request mix, seeds, fault timing, and protected fixtures in runner-only storage. A sealed trace for one task tests a candidate on unseen inputs. A held-out task tests whether an improved optimizer transfers across tasks.

### Task score and runtime grade

The task scorer owns the workload-specific score. The harness owns the enforcement checks for a valid trial, including the resource tier, allowed configuration, and complete measurement output. Preserve the score in machine-readable form alongside individual target outcomes. An average score and an all-targets pass answer different questions, so report both. The benchmark can rank valid passing candidates within a task revision and budget regime. Cross-task aggregates require a documented normalization.

The first scorer adapter should accept the driver’s observations and check results, return a structured score, and have no dependency on the agent or leaderboard. If Ronald’s implementation already emits a score, wrap that output and keep its semantics. Do not reimplement his formula in the infrastructure.

### Internal adapter and benchmark process

Keep one harness-side adapter for each supported task family. The adapter converts the author’s config into a public task view, validates a candidate against its allowed actions, and prepares the trial specification. Keep task selection and budget decisions in the harness. The bench worker receives one resolved trial at a time.

| Hook | Input | Output |
| --- | --- | --- |
| Load task | Task config and approved fixtures | Normalized task revision, public fields, and trusted input references. |
| Prepare | Task revision, candidate, tier, mode, scenario, and seed | A resolved trial spec with readiness, warm-up, measurement, fault, and timeout settings. |
| Execute | Trial spec, disposable database endpoint, and artifact directory | Raw workload observations and stage timings. |
| Grade | Observations, oracle output, and task targets | Score, metrics, per-target outcomes, and a terminal trial status. |

Use the existing `--spec` JSON convention as the local worker starting point. The worker emits one terminal JSON result on stdout and sends diagnostic text to stderr or artifact files. The harness adds trusted host measurements, identifiers, and budget charges. Set a schema version on both the trial spec and result. A process exit with missing or invalid JSON becomes a structured infrastructure error. A completed workload with missed targets still returns a valid result.

## Jeff’s agent interface

The existing client uses `ALLOCBENCH_GATEWAY_URL` and `ALLOCBENCH_RUN_KEY` and sends the run key as a bearer token. Reuse that mechanism for the local container launcher. Keep the current request shape for the first Postgres configuration tasks.

| Existing endpoint | Contract |
| --- | --- |
| `GET /env/task` | Return the public task view, available tiers, price schedule, and budget. |
| `POST /env/verify` | Accept `config`, `tier`, optional `scenarios`, and `fidelity_s`. Validate the request and run a public trial. Return the current result fields, charge, and remaining budget. |
| `POST /env/submit` | Accept `config` and `tier`. Freeze the candidate and return the incumbent ID and validation status. Hidden grading remains on the harness side. |
| `GET /env/budget` | Return budget remaining and spend by category. |
| `POST /v1/chat/completions` | Proxy model requests through the trusted gateway and record usage. |

```json
{
  "config": {"work_mem": "16MB"},
  "tier": "M",
  "fidelity_s": 30
}
```

Use an internal normalized candidate record so a future typed submission can work without making every agent learn a new protocol. If a task calls for SQL migrations or a service image, agree on acceptance and execution rules before adding that submission type. The runner applies task-authorized capabilities through an explicit adapter.

Preserve the existing status conventions. A `402` budget refusal means the next verification did not start. A `422` rejection means the candidate or requested trial options failed validation. A started trial carries a verification ID and produces a result or a recorded failure. Give public responses only the details the agent needs to revise its candidate.

## Trial lifecycle

```mermaid
sequenceDiagram
    participant A as Agent
    participant H as Harness and ledger
    participant V as Verifier
    participant P as Fresh Postgres
    A->>H: Verify candidate
    H->>H: Validate and reserve budget
    H->>P: Provision tier and restore initial data
    H->>V: Start public workload
    V->>P: Send traffic and run checks
    V-->>H: Observations, checks, score
    H->>H: Save artifacts, settle charge, clean up
    H-->>A: Public result and remaining budget
    A->>H: Submit candidate
    H-->>A: Submission receipt
    H->>V: Schedule sealed grading on fresh trial resources
    V-->>H: Sealed result for the report
```

1. **Resolve and validate.** Pin the task revision, runner version, candidate hash, tier, scenario, seed, and trial mode. Validate configuration values and reserve the worst-case public verification charge before starting Docker resources.
2. **Provision and seed.** Start Postgres in its own CPU and memory allocation. Wait for readiness. Load a seed fixture or restore a pinned snapshot to a trial-specific volume. Apply the candidate and confirm the effective settings. Start the load generator with fixed resources.
3. **Run the workload.** Use the task’s warm-up and measured phases. Schedule arrivals independently of completion where the task models offered traffic. Apply any declared fault against a recorded trial clock. Record scheduled arrivals, completions, and outcome counts.
4. **Check and score.** Reconcile the workload observations, run the correctness checks, and call the task scorer. Capture database resources and task phase timings. Validate the result schema before the harness accepts the score.
5. **Finalize.** Persist raw and summarized results, settle the charge, and remove trial containers, volumes, and networks. Assign unique names and labels so timeout cleanup can find the right resources. One failed trial must leave the next trial able to start from its initial state.

An invalid configuration can be rejected before a trial. A candidate that runs and misses a gate is a scored failure. Runner failures such as image startup errors, missing logs, or a broken load generator get an explicit infrastructure status and stay out of rankings. Uncertain failures should surface with an error code and logs instead of being recorded as a zero workload score. Track infrastructure time and attach the retry or charge treatment to the run under one published policy.

## Telemetry, costs, and results

| Measure | Collection and interpretation |
| --- | --- |
| Latency | Use the client clock from scheduled arrival to completion so queueing counts. Report p50, p95, and p99 for completed requests and a separate deadline compliance rate over offered requests. |
| Throughput | Report offered rate, completion rate, and goodput. Goodput counts correct, unique requests that completed within their deadline per measurement second. |
| Reliability | Reconcile offered requests into correct on time, correct late, errors, skipped, timed out, and incorrect outcomes. Track recovery time only for tasks with a defined fault or recovery phase. Report the phase and sample count with each tail statistic. |
| Correctness | Run the task checker from the verifier and log individual gate results. Preserve the evidence needed to explain an incorrect outcome. |
| Service resources | Apply Docker CPU and memory limits to the database container. Read usage, peak memory, and OOM status from the trusted runtime. Use Postgres I/O, transaction, and WAL statistics as diagnostics. |
| Tuning effort | Record model input, cached input, and output tokens. Charge public trial time according to the frozen pricing rule, including setup, warm-up, resets, and measured time. Store raw units next to estimated or modeled dollar amounts. |
| Harness overhead | Record sealed grading and infrastructure retries separately so the team can budget machine time. Hold out the sealed grader’s results from the agent interface. |

A trial result should contain enough to rerun the measurement. This sample is illustrative.

```json
{
  "schema_version": 1,
  "trial_id": "trial-example",
  "task_id": "example-postgres",
  "task_revision": 1,
  "candidate_hash": "sha256:example",
  "mode": "dev",
  "status": "complete",
  "passed_targets": true,
  "score": {"value": 0.81, "version": 1},
  "gates": {"correctness": true, "resource_limits": true},
  "metrics": {"p99_ms": 31.4, "goodput_tps": 103.8, "offered": 3200},
  "resources": {"tier": "M", "cpu_seconds": 18.2, "peak_memory_mib": 410},
  "time_s": {"setup": 4.2, "warmup": 5, "measurement": 30},
  "artifacts": {"client_log": "client.jsonl", "checks": "checks.json"}
}
```

Capture the workload and image revisions, host profile, resource tier, price schedule, and public seed or sealed trace ID in run metadata. Keep the full sealed result and seeds in protected artifacts. Publish reviewed summaries and the raw measurements needed to understand the result. The existing `run.json`, `verify.jsonl`, `ledger.jsonl`, `incumbents.jsonl`, and `summary.json` are the starting artifact names.

### Repeatability and the leaderboard

Run one trial at a time on each scored host. Fix the dataset, image versions, warm-up, driver resources, and trace schedule. Preflight the load generator so an overloaded client cannot be mistaken for a slow database. Repeat a known candidate to estimate measurement noise before ranking small improvements. Freeze each task’s thresholds and demonstrate a passing reference and a failing control.

For the pilot, grade the selected submission at a small number of budget checkpoints. Deduplicate identical effective candidates against the same task revision, resource tier, runner, and trace set. The current hidden queue evaluates submitted incumbents up to a cap, so checkpoint grading is a deliberate change to bound runtime. Keep target attainment and service tier visible beside the score. Use a static report from versioned summaries before adding a live leaderboard service.

## How recursion fits

1. **Ordinary run.** A fixed optimizer solves a task using the public gateway and submits a candidate. The harness records the hidden score and the cost to reach it.
2. **Improver run.** A separately metered improver submits an optimizer revision to `POST /meta/evaluate` and polls `GET /meta/evaluate/{job_id}`. The orchestrator starts scoped child agents on training tasks and charges their model calls and public trials to the parent meta-budget.
3. **Select and freeze.** The improver declares its selected optimizer through `POST /meta/result`. Save a version and digest. The training response may include training fitness. Held-out task scores and artifacts remain sealed until after the comparison.
4. **Evaluate transfer.** Run the original and revised optimizers on the same held-out tasks with paired seeds, equal task budgets, and the same base model and gateway pricing. Report tuning effort, target attainment, and the separate cost of improving the optimizer. One bounded generation is enough to exercise the mechanism.

Treat model-written optimizer source as untrusted. Start ordinary and child agents through the isolated local container launcher. The existing host-process launcher is suitable for trusted scripted fixtures. Keep Docker access, verifier inputs, and credentials outside all child agent containers. Run IDs and timeouts tie child cleanup back to the parent. The benchmark, task definitions, scorer, and metering remain fixed while the optimizer changes.

## Build order and acceptance checks

| Stage | What to implement | What proves it works |
| --- | --- | --- |
| 1. Agree on the contracts | Map one real Ronald config into a proposed `TaskSpec` and sample result. Agree with Jeff on the existing config-and-tier request. | Task authors can supply a package, and the agent client can name a candidate without depending on Docker internals. |
| 2. Split and run a trial | Reuse the Postgres runner and log parser. Put database and verifier in separate resource allocations. Add a task adapter, trial IDs, deadlines, and cleanup. | A single CLI invocation runs a fixture, returns JSON, and leaves no trial resources. Repeat it with a rejected candidate and a timed-out workload. |
| 3. Prove the measurements | Add phase telemetry, offered-load reconciliation, scorer integration, and a calibration path. | A known passing candidate and known failing candidate separate on repeat trials. An injected harness failure is classified separately. |
| 4. Connect the agent | Add the local Docker launcher and connect to the existing gateway with a scoped run key. | End-to-end `task → verify → budget → submit → hidden grade` works. The agent sees public results and a receipt. The report sees sealed results. |
| 5. Publish a comparison | Write the normalized summaries and build a static report. | Run one search baseline and one agent on the same task revision and budget. The report traces every score and charge back to a run. |
| 6. Exercise recursion | Reuse the existing meta routes with a bounded number of candidates and one generation. | Child trials charge the parent. Training and held-out task sets stay separate. The original and revised optimizers produce comparable artifacts. |

## Decisions to settle with the team

- **Ronald and Calvin.** Share one actual config and score output. Agree on which targets are hard gates, which metrics are diagnostic, and how a workload defines development and sealed inputs.
- **Jeff.** Agree on the local agent image entry point, gateway networking, and the candidate types his first client can send. Keep the initial payload compatible with `config` and `tier`.
- **Benchmark owner.** Choose the first ranked host and freeze the initial trial timeout, resource tiers, result schema, and budget policy. Avoid comparing runs from different host profiles on the same leaderboard.

The first milestone is one trustworthy local Docker trial whose result Ronald can recognize, Jeff can invoke, and the leaderboard can consume. Then the teams can work independently against the agreed contract.
