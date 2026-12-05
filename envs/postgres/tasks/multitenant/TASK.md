# Task: multi-tenant scheduling (Postgres 17)

Eight tenants share one Postgres database. Every request goes through a proxy that holds a pool
of 32 database connections. You write the proxy's **scheduling policy**: which waiting request
gets the next free connection, which requests to reject, and which running queries to cancel.
You also pick a tier and Postgres knobs, as in the knob tasks.

One tenant is noisy. Which tenant, and how it is noisy, differs between runs and is not told
to you. Possibilities include many more requests than the others, a few very expensive
requests, or short bursts. Measure it.

## What you submit

A Python file (at most 200,000 bytes, standard library only) defining:

```python
class Policy:
    def __init__(self, max_workers: int, tenants: list[int]): ...
    def on_arrival(self, req, now: float) -> None: ...            # optional
    def on_done(self, req, now: float, service_s: float, status: str) -> None: ...  # optional
    def schedule(self, free_workers: int, now: float) -> dict:
        return {"run": [...], "reject": [...], "cancel": [...]}   # Requests or ids; all optional
```

- `req` has `id`, `tenant` (1..8), `op` (`get`, `list`, `update`, `report`), `arrival`,
  `started`, `attempts`. You may attach your own attributes.
- `schedule` is called after every batch of events and at least every 20 ms. `free_workers` is
  how many pooled connections are idle. Running more than that is ignored.
- `status` in `on_done` is `ok`, `error` or `cancelled`. A **cancelled** request goes back to
  waiting: run it again later or reject it. Its database work so far is wasted.
- A **rejected** request is answered immediately and never counts as good.
- Requests you never run time out and count as errors.
- `now` is a monotonic clock in seconds. The policy runs in its own process with no network
  credentials and no access to request arguments, so cost has to be learned from `service_s`.
- Exceptions in your callbacks are counted and logged. The proxy keeps going.

## Operations

| op | What it does | Latency cap |
|---|---|---|
| `get` | Read one account | 25 ms |
| `list` | Last 50 events of one account | 25 ms |
| `update` | Change one account's balance (durable commit) | 25 ms |
| `report` | Aggregate a range of a tenant's events. Size varies a lot by tenant. | 1000 ms |

Latency is measured by the client from when the request was due, so time spent waiting in your
queue counts.

## Gates (any failure scores 0)

1. **Quiet tenants stay fast:** every tenant except the noisy one must have at least 99% of its
   requests good (answered without error within the cap).
2. **Errors:** at most 0.1% of all requests may fail or time out. Rejections are not errors.
3. **Your policy must load** and define `Policy.schedule`.

## Score

SLO efficiency: good requests (all tenants, the noisy one included) per infrastructure dollar
of the database tier. Serving the noisy tenant counts, so blocking it entirely costs you.
Normalized between a single first-come-first-served queue and a strong reference policy.
