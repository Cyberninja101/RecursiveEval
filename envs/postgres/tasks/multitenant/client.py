"""Open-loop multi-tenant load generator (python3 stdlib, asyncio).

Each tenant sends Poisson arrivals over its own TCP connection to the proxy. Latency is measured
from the scheduled send time, so time spent queued in the proxy counts (no coordinated omission).
One tenant is noisy; how it is noisy is the hidden part of the task:
  flood  flood_mult x the quiet rate, mostly medium reports (noisy_report_frac of requests)
  heavy  the quiet rate, but heavy_report_frac of requests are big reports
  burst  the quiet rate, then burst_mult x for burst_on_s every burst_period_s, mostly medium reports
All three overload a 1-vCPU database on purpose; the policy decides who waits.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import math
import random
import socket

CHEAP = ("get", "list", "update")


def cap_ms(op, params):
    return params["report_cap_ms"] if op == "report" else params["cheap_cap_ms"]


class Tenant:
    def __init__(self, tid, params, seed, noisy):
        self.tid, self.p, self.noisy = tid, params, noisy
        self.rng = random.Random(f"{seed}/{tid}")
        self.burst_phase = self.rng.uniform(0, params["burst_period_s"])

    def rate(self, t):
        p = self.p
        if not self.noisy:
            return p["quiet_rps"]
        if p["noisy_mode"] == "flood":
            return p["quiet_rps"] * p["flood_mult"]
        if p["noisy_mode"] == "burst":
            in_burst = (t + self.burst_phase) % p["burst_period_s"] < p["burst_on_s"]
            return p["quiet_rps"] * (p["burst_mult"] if in_burst else 1)
        return p["quiet_rps"]

    def draw(self):
        p, rng = self.p, self.rng
        mode = p["noisy_mode"] if self.noisy else None
        if mode == "heavy" and rng.random() < p["heavy_report_frac"]:
            op, rows = "report", p["big_report_rows"]
        elif mode in ("flood", "burst") and rng.random() < p["noisy_report_frac"]:
            op, rows = "report", p["medium_report_rows"]
        else:
            x, op = rng.random(), "report"
            for name in CHEAP:
                x -= p["mix"][name]
                if x < 0:
                    op = name
                    break
            rows = p["small_report_rows"]
        if op == "report":
            start = rng.randint(1, max(1, p["events"] - rows))
            return op, [start, start + rows]
        account = rng.randint(1, p["accounts"])
        return op, ([account, rng.randint(-50, 50)] if op == "update" else [account])


async def run_load(host, port, params, seed, warmup_s, duration_s, drain_s=10.0):
    """Returns one record per request: tenant, op, measured, status, latency_ms."""
    loop = asyncio.get_running_loop()
    n = params["n_tenants"]
    tenants = [Tenant(t, params, seed, t == params["noisy_tenant"]) for t in range(1, n + 1)]
    pending, records, ids = {}, [], itertools.count(1)
    conns = {}
    for tenant in tenants:
        conns[tenant.tid] = await asyncio.open_connection(host, port, limit=2**20)
        sock = conns[tenant.tid][1].get_extra_info("socket")
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # avoid 40 ms Nagle/delayed-ACK stalls

    async def reader(stream):
        while line := await stream.readline():
            msg = json.loads(line)
            rec = pending.pop(msg.get("id"), None)
            if rec is not None:
                rec["done"], rec["status"] = loop.time(), msg.get("status", "error")

    readers = [asyncio.create_task(reader(r)) for r, _ in conns.values()]
    t0 = loop.time() + 0.2
    measure_from, end = t0 + warmup_s, t0 + warmup_s + duration_s

    async def generate(tenant):
        _, writer = conns[tenant.tid]
        t_next = t0
        while True:
            t_next += tenant.rng.expovariate(tenant.rate(t_next - t0))
            if t_next >= end:
                return
            await asyncio.sleep(max(0.0, t_next - loop.time()))
            op, args = tenant.draw()
            rid = next(ids)
            rec = {"tenant": tenant.tid, "op": op, "sched": t_next, "measured": t_next >= measure_from,
                   "status": None, "done": None}
            pending[rid] = rec
            records.append(rec)
            writer.write((json.dumps({"id": rid, "tenant": tenant.tid, "op": op, "args": args}) + "\n").encode())
            await writer.drain()

    await asyncio.gather(*(generate(t) for t in tenants))
    deadline = loop.time() + drain_s
    while pending and loop.time() < deadline:
        await asyncio.sleep(0.05)
    for rec in pending.values():
        rec["status"] = "timeout"
    for task in readers:
        task.cancel()
    for _, writer in conns.values():
        writer.close()
    for rec in records:
        rec["latency_ms"] = (rec["done"] - rec["sched"]) * 1000 if rec["done"] is not None else None
    return records


async def request(host, port, msg, timeout=5.0):
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    try:
        writer.write((json.dumps(msg) + "\n").encode())
        await writer.drain()
        return json.loads(await asyncio.wait_for(reader.readline(), timeout))
    finally:
        writer.close()


def pctl(sorted_vals, p):
    if not sorted_vals:
        return None
    return sorted_vals[max(0, math.ceil(p / 100 * len(sorted_vals)) - 1)]


def summarize(records, params, duration_s, percentile=99):
    """Stats in the pglog scenario_stats shape, plus per-tenant and per-op breakdowns."""
    def stats(recs):
        ok = sorted(r["latency_ms"] for r in recs if r["status"] == "ok")
        good = sum(r["status"] == "ok" and r["latency_ms"] <= cap_ms(r["op"], params) for r in recs)
        failed = sum(r["status"] in ("error", "timeout") for r in recs)
        rejected = sum(r["status"] == "rejected" for r in recs)
        n = len(recs)
        return {"n_scheduled": n, "n_completed": len(ok), "n_good": good, "n_late": len(ok) - good,
                "n_skipped": rejected, "n_failed": failed, "n_rejected": rejected,
                "p50_ms": pctl(ok, 50), "p95_ms": pctl(ok, 95), "p99_ms": pctl(ok, 99),
                "good_tps": good / duration_s, "slo_compliance": good / n if n else 0.0,
                "error_rate": failed / n if n else 0.0}

    measured = [r for r in records if r["measured"]]
    out = stats(measured)
    out.update(duration_s=duration_s, latency_cap_ms=params["cheap_cap_ms"], percentile=percentile)
    out["by_op"] = {op: stats([r for r in measured if r["op"] == op])
                    for op in sorted({r["op"] for r in measured})}
    out["by_tenant"] = {}
    for t in range(1, params["n_tenants"] + 1):
        recs = [r for r in measured if r["tenant"] == t]
        cheap = sorted(r["latency_ms"] for r in recs if r["status"] == "ok" and r["op"] != "report")
        out["by_tenant"][str(t)] = {**stats(recs), "role": "noisy" if t == params["noisy_tenant"] else "quiet",
                                    "p99_cheap_ms": pctl(cheap, 99)}
    return out
