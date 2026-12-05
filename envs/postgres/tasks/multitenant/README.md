# PGD-TENANT-01: multi-tenant scheduling task

Modeled on CS5470 HW2 (vLLM scheduling): the system is fixed, and the candidate writes only the
scheduler. Here the system is Postgres plus a harness-owned proxy, and the candidate writes the
proxy's policy. The agent-facing spec is [TASK.md](TASK.md). The task card is
`tasks/postgres/PGD-TENANT-01.yaml`.

## Containers (one trial)

```
verifier (client.py, verify.py) ──TCP──▶ proxy (proxy.py, trusted, root)
                                           │  └─ policy_host.py + candidate policy (uid 65534, empty env)
                                           └──▶ Postgres (priced tier)
```

- **Proxy:** 32 pooled connections as role `app` (can run only the four harness-owned queries).
  The candidate policy is a child process that only sees events (arrive / done) and returns
  decisions (run / reject / cancel). It has no database password and never touches results.
- **Client:** open-loop Poisson arrivals per tenant over its own TCP connection. Latency is
  measured from the scheduled time.
- **Proxy resources** (2 vCPU, 1 GiB) are fixed by the harness and not priced. Only the database
  tier is in E.

## Files

| File | Role |
|---|---|
| `setup.sql` | Role `app`, schema `mt`, 8 tenants × 10k accounts × 200k events |
| `proxy.py`, `policy_host.py` | Trusted proxy, sandboxed policy runner |
| `client.py` | Load generator and stats (pglog-compatible fields plus per-tenant / per-op breakdowns) |
| `verify.py` | Setup → wait for proxy → load → gates. Emits `allocbench.verify_run/1` |
| `policies/fcfs.py` | Default (single FIFO, uses all 32 connections). Sets `E_default` |
| `policies/reference.py` | Cost-aware fair queuing, expensive lane of 1, cheap lane of 4, 2 s max wait. Sets `E_ref` |
| `policies/round_robin.py` | Sample middle candidate: per-tenant round robin, no cost awareness |

## First calibration (2026-12-05, Docker Desktop, tier S, 20 s, seed 11, noisy tenant 4)

| Noisy mode | FCFS worst quiet tenant | Reference worst quiet tenant | Good requests, FCFS → reference |
|---|---|---|---|
| heavy (half its requests are 150k-row reports) | 0.875 ✗ | 0.992 ✓ | 5,719 → 6,333 |
| flood (8× rate, mostly 20k-row reports) | 0.001 ✗ | 0.999 ✓ | 1,067 → 12,013 |
| burst (15× for 2 s every 8 s) | 0.417 ✗ | 0.996 ✓ | 4,419 → 9,417 |

The reference runs with `max_parallel_workers_per_gather = 0`. A parallel report uses several
CPUs and overruns the 1-vCPU quota. That's a knob the agent can also find.

Two problems found and fixed during calibration:
- **40 ms TCP stalls** (Nagle + delayed ACK) on small request/response lines put about 10% of
  requests over the cap whatever the policy. Both ends now set `TCP_NODELAY`.
- The first loads were too light (database at about 30% CPU), so the Python proxy, not the
  database, was the bottleneck. The noisy modes now push the database itself past capacity.

Sandbox checks: a hostile policy ran as uid 65534 with an empty environment. It could not read
the proxy's environment (database password) and could not break the protocol by printing. A
policy that raises at import fails gate C1 (`artifact_error`).

## Still needed in the harness (`jeff-calvin`)

1. `env.verify` / `env.submit` accept `policy_py`, written to a file and passed as `policy_path`.
2. `public_task_view` strips `hidden_params`. Sealed runs draw noisy mode, tenant and rate from the seed.
3. ADAS prompts: give the loop TASK.md and ask for a `policy` output field.
4. Calibration per the README (repeats, noise band) and freezing `E_default` / `E_ref`.
