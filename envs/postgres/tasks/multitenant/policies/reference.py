"""Reference policy (sets E_ref): cost-aware fair queuing with an expensive lane and admission control.

* Learns each (tenant, operation)'s service time from completions (moving average).
* Two lanes. Requests expected to take 2 ms or more are "expensive" and run one at a time, so
  reports cannot crowd the CPU. Cheap requests run up to 4 at a time (they mostly wait on I/O).
  On a small tier, running more at once makes every query slower, including the cheap ones.
* Within each lane, start-time fair queuing: the tenant that has used the least estimated
  database time goes next. A tenant returning from idle cannot spend saved-up credit.
* A request that has waited over 2 s is rejected instead of left to time out.
* Pair with config max_parallel_workers_per_gather = 0: a parallel report uses several CPUs at once.
"""
from collections import deque

DEFAULT_COST_S = {"get": 0.001, "list": 0.002, "update": 0.002, "report": 0.02}
EXPENSIVE_S = 0.002
LANE_SLOTS = {"cheap": 4, "expensive": 1}
MAX_WAIT_S = 2.0


class Policy:
    def __init__(self, max_workers, tenants):
        self.cost = {}
        self.vtime = {t: 0.0 for t in tenants}
        self.queues = {lane: {t: deque() for t in tenants} for lane in LANE_SLOTS}
        self.running = {lane: 0 for lane in LANE_SLOTS}
        self.max_workers = max_workers

    def estimate(self, req):
        return self.cost.get((req.tenant, req.op), DEFAULT_COST_S[req.op])

    def idle(self, tenant):
        return not any(q[tenant] for q in self.queues.values())

    def on_arrival(self, req, now):
        t = req.tenant
        if self.idle(t):  # no hoarded credit: rejoin at the busiest-tenant floor
            busy = [self.vtime[u] for u in self.vtime if not self.idle(u)]
            self.vtime[t] = max(self.vtime[t], min(busy) if busy else self.vtime[t])
        req.est = self.estimate(req)
        req.lane = "expensive" if req.est >= EXPENSIVE_S else "cheap"
        self.queues[req.lane][t].append(req)

    def on_done(self, req, now, service_s, status):
        self.running[req.lane] -= 1
        key = (req.tenant, req.op)
        if status == "ok":
            self.cost[key] = 0.8 * self.cost.get(key, service_s) + 0.2 * service_s
        elif status == "cancelled":
            self.queues[req.lane][req.tenant].appendleft(req)

    def schedule(self, free_workers, now):
        run, reject = [], []
        for lanes in self.queues.values():
            for q in lanes.values():
                while q and now - q[0].arrival > MAX_WAIT_S:
                    reject.append(q.popleft())
        for lane in ("cheap", "expensive"):
            queues = self.queues[lane]
            while len(run) < free_workers and self.running[lane] < LANE_SLOTS[lane]:
                ready = [t for t, q in queues.items() if q]
                if not ready:
                    break
                req = queues[min(ready, key=self.vtime.get)].popleft()
                run.append(req)
                self.running[lane] += 1
                self.vtime[req.tenant] += req.est
        return {"run": run, "reject": reject}
