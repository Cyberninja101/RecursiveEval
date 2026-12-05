# RecursiveEval

**[Watch the YouTube demo](https://www.youtube.com/watch?v=3Ohcv0W7GCg) · [Try the interactive demo](https://cyberninja101.github.io/RecursiveEval/#demo) · [Read the write-up](WRITEUP.md) · [Pilot results](results.md)**

RecursiveEval measures how much AI agents and search methods spend tuning Postgres to meet latency, throughput, correctness, and reliability targets. It tracks model tokens and verification time, then checks the submitted design on a sealed workload. A self-improvement run tests whether a revised optimizer makes better use of the same budget.

Built for the **Systems track** at the Frontier AI Evals Hackathon at Cornell.

## Install

Use Python 3.11 or newer and Docker on macOS or Linux. Start Docker before running a verification.

```bash
git clone https://github.com/Cyberninja101/RecursiveEval.git
cd RecursiveEval
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

The editable install gives you the `allocbench` command and keeps task cards, fixtures, and price files available from the checkout. The first local verification pulls the pinned Postgres image and builds the verifier.

## Run a benchmark locally

```bash
allocbench tasks
allocbench verify --smoke --output runs/smoke.json
allocbench verify --task PGD-FANOUT-01 --candidate reference \
  --variant dev --seed 7 --output runs/fanout-reference.json
```

The smoke test runs a three-second `pgbench` workload. The named verification runs a built-in SQL bundle against the same workload settings used by the browser demo. These commands work with Docker and require no model key.

Fresh runs can differ with host load. Use repeated trials when comparing candidates.

```bash
# Try a scheduling policy with a different traffic pattern.
allocbench verify --task PGD-TENANT-01 --candidate round_robin \
  --variant flood --seed 11 --output runs/tenant-round-robin.json

# Run your own resolved trial JSON.
allocbench verify --spec path/to/trial.json --output runs/trial.json
```

`verify` emits an `allocbench.verify_run/1` JSON record with latency, deadline-qualified throughput, errors, gate checks, resource use, and trial time. A completed measurement can report an SLO miss and still exit successfully. Invalid input or a verifier failure returns a nonzero exit code.

| Task | What changes | What the verifier checks |
| --- | --- | --- |
| `PG-01`, `PG-02`, `PG-04` | Postgres settings and resource tier | Transaction latency, goodput, and balance invariants |
| [`PGD-FANOUT-01`](envs/postgres/tasks/fanout/TASK.md) | SQL routines that write and fetch a social feed | Correctness, freshness, and on-time throughput |
| [`PGD-TENANT-01`](envs/postgres/tasks/multitenant/TASK.md) | Scheduling policy for tenants sharing a database | Whether quiet tenants meet their deadlines under competing load |

Use `allocbench tasks --json` for available named candidates and variants. The local Docker verifier handles steady knob trials and both design tasks. The task cards and [benchmark protocol](benchmarks/protocol.md) describe additional workload scenarios and scoring details.

## How it works

```mermaid
flowchart LR
    T["Task card<br/>workload, rules, targets"] --> H["Harness + gateway"]
    C["allocbench CLI"] --> H
    A["Agent or search method"] <-->|"Public trials and submissions"| H
    H --> V["Verifier + load driver"]
    V <-->|"Traffic and checks"| P["Fresh, resource-capped Postgres"]
    H --> L["Cost ledger<br/>model tokens + trial time"]
    V --> R["Measurements and gate outcomes"]
    L --> S["Report"]
    R --> S
```

The harness gives the optimizer public feedback while it experiments. Each trial runs against a fresh database, and the gateway records what the optimizer spent. When the optimizer submits its choice, the harness runs sealed verification and records the result for the report. The optimizer sees a submission receipt.

```mermaid
sequenceDiagram
    participant A as Optimizer
    participant H as Harness
    participant P as Postgres verifier
    loop Within the tuning budget
        A->>H: Verify a candidate
        H->>P: Run a public workload
        P-->>H: Measurements and correctness checks
        H-->>A: Feedback and remaining budget
    end
    A->>H: Submit selected candidate
    H-->>A: Submission receipt
    H->>P: Run sealed workload
    P-->>H: Final grade for the report
```

For a recursive run, an improver proposes a new optimizer. The harness evaluates revisions on training tasks, charges that work to a separate improvement budget, and saves the selected version. A held-out comparison runs frozen versions under matched budgets. [Harness and API](HARNESS.md) · [Verification contract](benchmarks/verification_ideas.md)

## Run an agent

Configure an OpenAI-compatible provider in `.env.local` in the checkout.

```dotenv
ALLOCBENCH_UPSTREAM_BASE_URL=https://ai-gateway.vercel.sh/v1
ALLOCBENCH_UPSTREAM_API_KEY=your-provider-key
ALLOCBENCH_HIDDEN_SALT=your-private-random-salt
```

Choose a model listed in the [price sheet](prices/2026-12-05.yaml). The commands below use the model and local Docker launcher from the pilot. The `--smoke` flag shortens the sealed evaluation for development runs.

```bash
allocbench run-task --task PG-01 --bench local-docker --launcher docker \
  --model alibaba/qwen4-35b-a3b --budget 0.50 --smoke

allocbench calibrate --task PGD-FANOUT-01 --bench local-docker \
  --smoke --runs runs/fanout-demo

allocbench dgm --train PGD-FANOUT-01 --bench local-docker --launcher docker \
  --runs runs/fanout-demo --smoke --model alibaba/qwen4-35b-a3b \
  --generations 1 --selfimprove-size 1 --meta-budget 3.0 \
  --child-budget 0.50 --step-budget 0.50 \
  --max-tokens 12000 --reasoning-max-tokens 2000

allocbench report runs/fanout-demo/dgm/improver/R1/seed0
```

Check provider charges and use the predefined budget flags for live model runs. The Docker agent launcher and the database verifier are separate. Use trusted scripted loops when running the host-process launcher. [Pilot reproduction details](WRITEUP.md#reproduce)

## Read or regenerate results

- **[Browser demo](https://cyberninja101.github.io/RecursiveEval/#demo)** compares recorded public development trials and gives you the corresponding CLI command.
- **[Pilot results](results.md)** describe the measured runs, the score definitions, and their limits.
- **[Analysis guide](analysis/README.md)** covers running suites and generating the local leaderboard.
- **[Benchmark protocol](benchmarks/protocol.md)** preserves the detailed scoring model, resource tiers, calibration rules, and research roadmap.

To refresh the browser demo from the archived trial JSON, run `allocbench export-demo --output docs/demo.json`. To preview the site locally, run `python3 -m http.server 8000 --directory docs`. GitHub Pages publishes `main` → `/docs`.

## Run the tests

```bash
python -m pip install -e '.[dev]'
python -m pytest -q
```
