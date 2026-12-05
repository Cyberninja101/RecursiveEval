"""Default policy (sets E_default): one shared first-come-first-served line.

Every free worker takes the oldest waiting request, whoever sent it. A noisy tenant's requests
fill the line and the pool, and everyone else waits behind them.
"""
from collections import deque


class Policy:
    def __init__(self, max_workers, tenants):
        self.queue = deque()

    def on_arrival(self, req, now):
        self.queue.append(req)

    def on_done(self, req, now, service_s, status):
        if status == "cancelled":
            self.queue.appendleft(req)

    def schedule(self, free_workers, now):
        run = []
        while self.queue and len(run) < free_workers:
            run.append(self.queue.popleft())
        return {"run": run}
