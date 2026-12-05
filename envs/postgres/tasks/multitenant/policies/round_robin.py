"""Sample middle candidate: per-tenant round robin, all 32 connections, no cost awareness.

Fixes the flood case (a tenant can't take every turn) but not the heavy case: one big report
still holds a connection and the CPU for as long as it runs.
"""
from collections import deque


class Policy:
    def __init__(self, max_workers, tenants):
        self.queues = {t: deque() for t in tenants}
        self.order = list(tenants)
        self.next = 0

    def on_arrival(self, req, now):
        self.queues[req.tenant].append(req)

    def on_done(self, req, now, service_s, status):
        if status == "cancelled":
            self.queues[req.tenant].appendleft(req)

    def schedule(self, free_workers, now):
        run = []
        while len(run) < free_workers and any(self.queues.values()):
            tenant = self.order[self.next % len(self.order)]
            self.next += 1
            if self.queues[tenant]:
                run.append(self.queues[tenant].popleft())
        return {"run": run}
