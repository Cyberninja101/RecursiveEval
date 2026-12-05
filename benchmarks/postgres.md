# Local Postgres benchmark environment

Build one local Docker environment that can run task packages from Ronald and Calvin and evaluate candidates from Jeff’s agent container. The benchmark owns execution, measurement, and grading. Task authors own the workloads, correctness rules, and service targets.

## Run the local verification smoke test

Start Docker, then run from the repository root with Python 3.11 or newer.

```bash
python3 -m envs.postgres.local_runner --spec envs/postgres/local_bench/smoke.json
```

The first invocation pulls pinned Postgres and builds a verifier image. Each trial runs Postgres and the verifier on one private Docker network with separate CPU and memory limits. The command emits an `allocbench.verify_run/1` JSON record with timings, per-scenario latency and goodput, and correctness checks. Add `--output result.json` to save the record as well. The runner cleans up trial containers, data volumes, and the network.

This first slice supports steady-load `pgbench` trials from resolved JSON specs. The smoke fixture exercises the runtime. Task manifest loading, burst and fault scenarios, and the agent gateway are subsequent integration work. See the [Zenchang Postgres environment integration plan](zenchang-postgres-environment-integration-plan.md).

## Architecture

```mermaid
flowchart TD
    CLI["CLI"] --> H["Trusted harness<br/>Python orchestrator + FastAPI gateway"]
    T["Task package<br/>seed data, workload, oracle, targets"] --> H
    A["Jeff’s agent container"] <-->|"task / verify / submit / budget"| H
    H -->|"Metered model requests"| M["Model provider"]
    H -->|"Fresh trial"| V["Benchmark container<br/>load driver + verifier"]
    V <-->|"Workload and SQL checks"| P["Postgres container<br/>enforced CPU and memory"]
    V -->|"Metrics and gate results"| H
    H --> R["JSON results and cost ledger<br/>leaderboard reads these"]
```

Run the existing Python orchestrator and FastAPI gateway in the trusted runner. Use Docker Engine and Compose for local containers and private networks. The benchmark image packages the matching Postgres client tools, Python runner, and telemetry parser. It talks to a separate pinned Postgres image on a private trial network. The trusted runner alone controls Docker and owns model credentials. The agent uses a per-run key on a gateway-only network. Trial storage and grader inputs stay on the benchmark side.

## Inputs and outputs

| Owner | Contract |
| --- | --- |
| Ronald and Calvin | Provide a versioned task ID and manifest, a seed/reset entry point, a load driver, a correctness checker, declared SLOs, allowed submission type, and development and held-out workload definitions. |
| Benchmark | Accept task revision, candidate, resource tier, seed, and run mode. Create a fresh database, apply the candidate, run the driver, check correctness, and tear down trial resources on success, failure, or timeout. |
| Jeff | Start the agent image with the gateway URL and a scoped run key. Use the existing task, verification, submission, and budget endpoints. |
| Leaderboard | Read versioned JSON summaries and optional raw event logs. Key results by task revision, optimizer version, seed, and budget. |

Keep task inputs declarative where possible. Load task-authored SQL and workload code as trusted fixtures. Keep the candidate narrow initially, using typed, validated configuration or another explicitly supported submission type. New tasks can extend the submission contract through an adapter.

## Agent access and recursion

1. Read the public task contract with `GET /env/task`.
2. Send a candidate to `POST /env/verify`. The harness reserves budget, runs the candidate on development inputs, and returns diagnostics and the charge. `GET /env/budget` shows what remains.
3. Declare the selected candidate using `POST /env/submit`. The harness freezes it and queues sealed grading. The agent receives a receipt and continues using public feedback only.
4. Run the improver in a separate session with a meta-budget. It submits a revised optimizer to the existing `/meta/evaluate` route. The harness starts child agents on training tasks, charges evaluations to the parent, and returns training feedback. Freeze the selected optimizer version, then compare it with the original on the same held-out tasks, paired seeds, and matched tuning budgets.

The optimizer is the thing that changes between generations. The benchmark image, grader, task split, service targets, and metering remain fixed for the comparison.

## Telemetry

| Dimension | Measurement |
| --- | --- |
| Correctness | Task-defined checks run outside the candidate and produce explicit gate results. |
| Latency and throughput | Report client p50/p95/p99 and correct on-time completions per second. Count skips, errors, and timeouts against the offered workload. Document the measurement window and warm-up. |
| Reliability | Report the error fraction and measure recovery when the task defines a failure or recovery phase. |
| Service resources | Enforce database CPU and memory limits. Report the tier, CPU time, peak memory, and OOM events. |
| Tuning effort | Record model tokens and trial time, including failed trials, setup and resets. Publish raw units alongside any modeled dollar charges. |

Use Postgres diagnostic counters to explain results. Grade from client observations and the correctness oracle. A runner failure returns an infrastructure error and stays out of the leaderboard.

## Build sequence

1. Reuse the Docker runner, pgbench parser, gateway, and ledger in Jeff’s branch. The combined Postgres and pgbench image passed a small local Docker smoke test. Extract the benchmark and database into separate resource allocations for scored runs.
2. Implement the task adapter, versioned trial result, deadlines, and cleanup. Prove the interface with a small smoke fixture and a verifier that rejects invalid results.
3. Connect Jeff’s container to the gateway and verify the full public-test, budget, submission, and sealed-grading path. Add the local container launcher before executing model-written optimizer revisions.
4. Wire the static report to the emitted JSON. Test one improver generation and frozen held-out evaluation after a normal agent run works end to end.

Use Docker Desktop for development and a single fixed host for each ranked comparison. The database benchmark is local. Live model calls still need a provider account or a local model endpoint.
