"""Runs the candidate scheduling policy (untrusted) as uid 65534 with an empty environment.

Usage (started by proxy.py): policy_host.py <policy.py> <max_workers> <n_tenants>

The candidate file must define:

    class Policy:
        def __init__(self, max_workers: int, tenants: list[int]): ...
        def on_arrival(self, req: Request, now: float) -> None: ...
        def on_done(self, req: Request, now: float, service_s: float, status: str) -> None: ...
        def schedule(self, free_workers: int, now: float) -> dict:
            return {"run": [...], "cancel": [...], "reject": [...]}   # Requests or ids; all optional

on_arrival / on_done may be omitted. status is "ok", "error" or "cancelled". A cancelled request
is queued again: run it later or reject it.
"""
import importlib.util
import json
import sys
import traceback


class Request:
    """What the policy knows about a request. Extra attributes may be set freely."""

    def __init__(self, id, tenant, op, arrival):
        self.id, self.tenant, self.op, self.arrival = id, tenant, op, arrival
        self.started = None      # set when the policy runs it
        self.attempts = 0        # times started (more than 1 after a cancel)

    def __repr__(self):
        return f"Request(id={self.id}, tenant={self.tenant}, op={self.op!r})"


def ids(items, registry):
    out = []
    for item in items or []:
        rid = item.id if isinstance(item, Request) else item
        if type(rid) is int and rid in registry:
            out.append(rid)
    return out


def main():
    path, max_workers, n_tenants = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    out = sys.stdout
    sys.stdout = sys.stderr  # print() in the candidate goes to the log, not into the protocol
    try:
        spec = importlib.util.spec_from_file_location("candidate_policy", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        policy = module.Policy(max_workers, list(range(1, n_tenants + 1)))
        if not callable(getattr(policy, "schedule", None)):
            raise TypeError("Policy must define schedule(free_workers, now)")
    except BaseException as error:  # report any load failure, including SystemExit
        out.write(json.dumps({"ok": False, "error": f"{type(error).__name__}: {error}"[:1000]}) + "\n")
        out.flush()
        return
    on_arrival = getattr(policy, "on_arrival", None)
    on_done = getattr(policy, "on_done", None)
    out.write(json.dumps({"ok": True}) + "\n")
    out.flush()

    registry: dict[int, Request] = {}
    exceptions = 0

    def guarded(fn, *args):
        nonlocal exceptions
        try:
            return fn(*args)
        except Exception:
            exceptions += 1
            if exceptions <= 3:
                traceback.print_exc(file=sys.stderr)
            return None

    for line in sys.stdin:
        msg = json.loads(line)
        now = msg["t"]
        for ev in msg["events"]:
            if ev["type"] == "arrive":
                req = Request(ev["id"], ev["tenant"], ev["op"], now)
                registry[req.id] = req
                if on_arrival:
                    guarded(on_arrival, req, now)
            else:
                req = registry.get(ev["id"])
                if req is None:
                    continue
                if ev["status"] != "cancelled":
                    del registry[req.id]
                if on_done:
                    guarded(on_done, req, now, ev["service_s"], ev["status"])
        decision = guarded(policy.schedule, msg["free"], now) or {}
        if not isinstance(decision, dict):
            decision, exceptions = {}, exceptions + 1
        reply = {key: ids(decision.get(key), registry) for key in ("run", "cancel", "reject")}
        for rid in reply["run"]:
            registry[rid].started = now
            registry[rid].attempts += 1
        for rid in reply["reject"]:
            registry.pop(rid, None)
        reply["exceptions"] = exceptions
        out.write(json.dumps(reply) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
