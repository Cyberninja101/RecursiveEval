"""Upstream LLM rate limiting on the trusted side, so a provider's requests-per-minute cap never reaches a loop.

Vercel AI Gateway caps some models per account (alibaba/qwen4-35b-a3b: 5 requests/minute). Every process on this
host that uses the key shares that cap, so the limiter is host-wide: a rolling 60 s window of request timestamps in a
flock'd file per model. ALLOCBENCH_UPSTREAM_RPM=<n> turns it on (unset/0 = off). Independently, a 429 from upstream
is waited out (Retry-After, or the "Retry after Ns" text) and retried, up to max_wait_s in total.
"""
from __future__ import annotations

import fcntl
import os
import random
import re
import tempfile
import time
from pathlib import Path

WINDOW_S = 60.0


class HostRateLimiter:
    def __init__(self, rpm: int, lock_dir: str | None = None):
        self.rpm = rpm
        self.dir = Path(lock_dir or os.environ.get("ALLOCBENCH_RATE_DIR") or tempfile.gettempdir())

    def acquire(self, model: str) -> float:
        """Block until this host may send one more request for `model`. Returns seconds waited."""
        if self.rpm <= 0:
            return 0.0
        path = self.dir / f"allocbench-rpm-{re.sub(r'[^A-Za-z0-9_.-]', '_', model)}.txt"
        t0 = time.time()
        while True:
            with open(path, "a+") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                f.seek(0)
                now = time.time()
                ts = [t for t in (float(x) for x in f.read().split() if x) if now - t < WINDOW_S]
                if len(ts) < self.rpm:
                    ts.append(now)
                    f.seek(0)
                    f.truncate()
                    f.write("\n".join(f"{t:.3f}" for t in ts))
                    return now - t0
                wait = WINDOW_S - (now - min(ts)) + 0.25
            time.sleep(min(max(wait, 0.25), WINDOW_S) + random.uniform(0, 0.5))


def retry_after_s(r) -> float:
    h = r.headers.get("retry-after")
    try:
        return float(h)
    except (TypeError, ValueError):
        m = re.search(r"[Rr]etry after (\d+(?:\.\d+)?)\s*s", r.text or "")
        return float(m.group(1)) if m else 20.0


def post_limited(upstream, body: dict, limiter: HostRateLimiter, max_wait_s: float = 3600.0):
    """upstream.post with the host limiter and 429 waits. -> (response, seconds spent waiting)."""
    waited, deadline = 0.0, time.time() + max_wait_s
    while True:
        waited += limiter.acquire(body.get("model", ""))
        r = upstream.post("/chat/completions", json=body)
        if r.status_code != 429:
            return r, waited
        pause = retry_after_s(r) + random.uniform(0.5, 3.0)
        if time.time() + pause > deadline:
            return r, waited
        time.sleep(pause)
        waited += pause


def limiter_from_env() -> HostRateLimiter:
    return HostRateLimiter(int(os.environ.get("ALLOCBENCH_UPSTREAM_RPM") or 0))
