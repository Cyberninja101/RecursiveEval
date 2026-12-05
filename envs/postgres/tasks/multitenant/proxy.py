"""Trusted multi-tenant proxy: every tenant request passes through here on its way to Postgres.

Runs in its own container (as root). The candidate's scheduling policy runs in a child process
(policy_host.py) as uid 65534 with an empty environment, so it never holds the database
password and cannot answer requests itself. It only sees events and returns decisions:

    proxy -> policy: {"t", "free", "events": [{"type": "arrive" | "done", ...}]}
    policy -> proxy: {"run": [ids], "cancel": [ids], "reject": [ids], "exceptions": n}

Clients speak JSON lines over TCP on port 7000:
    {"id", "tenant", "op", "args"}  ->  {"id", "status": "ok" | "rejected" | "error", "rows"}
    {"op": "ping"}   -> {"status": "starting" | "ready" | "policy_error", "error"?}
    {"op": "stats"}  -> proxy counters
"""
from __future__ import annotations

import json
import os
import queue
import socket
import socketserver
import subprocess
import sys
import threading
import time

import psycopg

PORT = 7000
POOL = int(os.environ.get("POOL_SIZE", "32"))
N_TENANTS = int(os.environ.get("N_TENANTS", "8"))
TICK_S = 0.02
POLICY_PATH = "/policy/policy.py"
HOST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "policy_host.py")

SQL = {
    "get": ("SELECT balance FROM mt.accounts WHERE tenant = %s AND account_id = %s", 1),
    "list": ("SELECT seq, amount FROM mt.events WHERE tenant = %s AND account_id = %s "
             "ORDER BY seq DESC LIMIT 50", 1),
    "update": ("UPDATE mt.accounts SET balance = balance + %s WHERE tenant = %s AND account_id = %s", 2),
    "report": ("SELECT kind, count(*), sum(amount) FROM mt.events "
               "WHERE tenant = %s AND seq >= %s AND seq < %s GROUP BY kind", 2),
}


class Request:
    __slots__ = ("id", "cid", "tenant", "op", "args", "conn", "arrival", "state", "worker", "started")

    def __init__(self, rid, cid, tenant, op, args, conn):
        self.id, self.cid, self.tenant, self.op, self.args, self.conn = rid, cid, tenant, op, args, conn
        self.arrival, self.state, self.worker, self.started = time.monotonic(), "queued", None, None


class ClientConn:
    def __init__(self, wfile):
        self.wfile, self.lock = wfile, threading.Lock()

    def send(self, obj):
        data = (json.dumps(obj) + "\n").encode()
        with self.lock:
            try:
                self.wfile.write(data)
                self.wfile.flush()
            except OSError:
                pass


class Proxy:
    def __init__(self):
        self.status, self.error = "starting", None
        self.events: queue.Queue = queue.Queue()
        self.requests: dict[int, Request] = {}
        self.lock = threading.Lock()
        self.next_id = 0
        self.idle: queue.Queue = queue.Queue()
        self.workers: list[Worker] = []
        self.host = None
        self.stats = {"arrived": 0, "completed": 0, "errors": 0, "rejected": 0, "cancelled": 0,
                      "invalid_actions": 0, "policy_exceptions": 0, "policy_calls": 0, "policy_s": 0.0,
                      "max_running": 0}

    # ---- start-up --------------------------------------------------------
    def start(self):
        conninfo = ""  # libpq reads PGHOST / PGUSER / PGPASSWORD / PGDATABASE from the environment
        deadline = time.monotonic() + 600
        while True:  # the verifier creates role app during setup; wait for it
            try:
                psycopg.connect(conninfo, autocommit=True).close()
                break
            except psycopg.Error:
                if time.monotonic() > deadline:
                    self.status, self.error = "db_error", "could not connect as app"
                    return
                time.sleep(0.5)
        for i in range(POOL):
            worker = Worker(self, i, psycopg.connect(conninfo, autocommit=True))
            self.workers.append(worker)
            self.idle.put(worker)
            worker.start()
        try:
            self.host = subprocess.Popen(
                [sys.executable, "-I", HOST_PATH, POLICY_PATH, str(POOL), str(N_TENANTS)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=sys.stderr, text=True,
                env={}, user=65534, group=65534, extra_groups=[], cwd="/tmp", bufsize=1)
            hello = json.loads(self.host.stdout.readline() or '{"ok": false, "error": "policy host exited"}')
        except (OSError, ValueError) as error:
            hello = {"ok": False, "error": f"policy host failed: {error}"}
        if not hello.get("ok"):
            self.status, self.error = "policy_error", str(hello.get("error"))[:1000]
            return
        threading.Thread(target=self.policy_loop, daemon=True).start()
        self.status = "ready"

    # ---- requests --------------------------------------------------------
    def arrive(self, msg, conn):
        tenant, op, args = msg.get("tenant"), msg.get("op"), msg.get("args")
        if (op not in SQL or type(tenant) is not int or not 1 <= tenant <= N_TENANTS
                or not isinstance(args, list) or len(args) != SQL[op][1]
                or not all(type(a) is int for a in args)):
            conn.send({"id": msg.get("id"), "status": "error", "error": "bad request"})
            return
        with self.lock:
            self.next_id += 1
            req = Request(self.next_id, msg.get("id"), tenant, op, args, conn)
            self.requests[req.id] = req
            self.stats["arrived"] += 1
        self.events.put({"type": "arrive", "id": req.id, "tenant": tenant, "op": op})

    def finish(self, req, status, rows=None, error=None):
        with self.lock:
            req.state = "done"
            self.requests.pop(req.id, None)
            key = {"ok": "completed", "rejected": "rejected", "error": "errors"}[status]
            self.stats[key] += 1
        reply = {"id": req.cid, "status": status}
        if rows is not None:
            reply["rows"] = rows
        if error:
            reply["error"] = error
        req.conn.send(reply)

    # ---- the policy loop: the only thread that talks to the candidate -----
    def policy_loop(self):
        while True:
            batch = []
            try:
                batch.append(self.events.get(timeout=TICK_S))
                while len(batch) < 2000:
                    batch.append(self.events.get_nowait())
            except queue.Empty:
                pass
            message = {"t": time.monotonic(), "free": self.idle.qsize(), "events": batch}
            started = time.monotonic()
            try:
                self.host.stdin.write(json.dumps(message) + "\n")
                self.host.stdin.flush()
                actions = json.loads(self.host.stdout.readline())
            except (OSError, ValueError):
                self.policy_died()
                return
            self.stats["policy_calls"] += 1
            self.stats["policy_s"] += time.monotonic() - started
            self.stats["policy_exceptions"] = actions.get("exceptions", self.stats["policy_exceptions"])
            self.apply(actions)

    def apply(self, actions):
        for rid in actions.get("reject") or []:
            req = self.requests.get(rid)
            if req is None or req.state != "queued":
                self.stats["invalid_actions"] += 1
                continue
            self.finish(req, "rejected")
        for rid in actions.get("cancel") or []:
            req = self.requests.get(rid)
            if req is None or req.state != "running":
                self.stats["invalid_actions"] += 1
                continue
            req.worker.cancel(req)
        for rid in actions.get("run") or []:
            req = self.requests.get(rid)
            if req is None or req.state != "queued":
                self.stats["invalid_actions"] += 1
                continue
            try:
                worker = self.idle.get_nowait()
            except queue.Empty:
                self.stats["invalid_actions"] += 1  # more runs than free workers
                continue
            req.state, req.worker, req.started = "running", worker, time.monotonic()
            self.stats["max_running"] = max(self.stats["max_running"], POOL - self.idle.qsize())
            worker.assign(req)

    def policy_died(self):
        self.status, self.error = "policy_error", "policy host stopped responding"
        with self.lock:
            pending = [r for r in self.requests.values() if r.state == "queued"]
        for req in pending:
            self.finish(req, "error", error="policy host died")


class Worker(threading.Thread):
    """One pooled Postgres connection. Runs whatever request the policy hands it."""

    def __init__(self, proxy, index, conn):
        super().__init__(daemon=True)
        self.proxy, self.index, self.conn = proxy, index, conn
        self.inbox: queue.Queue = queue.Queue()
        self.current = None
        self.cancel_lock = threading.Lock()

    def assign(self, req):
        self.inbox.put(req)

    def cancel(self, req):
        with self.cancel_lock:
            if self.current is req:
                req.state = "cancelling"
                self.conn.cancel()

    def run(self):
        while True:
            req = self.inbox.get()
            with self.cancel_lock:
                self.current = req
            sql, _ = SQL[req.op]
            params = [req.tenant, *req.args] if req.op != "update" else [req.args[1], req.tenant, req.args[0]]
            started = time.monotonic()
            status, rows, error = "ok", None, None
            try:
                with self.conn.cursor() as cur:
                    cur.execute(sql, params)
                    rows = cur.rowcount if cur.description is None else len(cur.fetchall())
            except psycopg.errors.QueryCanceled:
                status = "cancelled"
            except psycopg.Error as e:
                status, error = "error", type(e).__name__
                if self.conn.closed:
                    self.conn = psycopg.connect("", autocommit=True)
            service = time.monotonic() - started
            with self.cancel_lock:
                self.current = None
            proxy = self.proxy
            if status == "cancelled":
                # Back to the queue: the policy must run it again (or reject it).
                with proxy.lock:
                    req.state, req.worker = "queued", None
                    proxy.stats["cancelled"] += 1
            proxy.idle.put(self)
            proxy.events.put({"type": "done", "id": req.id, "status": status, "service_s": service})
            if status != "cancelled":
                proxy.finish(req, status, rows=rows, error=error)


PROXY = Proxy()


class Handler(socketserver.StreamRequestHandler):
    def setup(self):
        # Small request/response lines + Nagle + delayed ACK = 40 ms stalls. Send immediately.
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        super().setup()

    def handle(self):
        conn = ClientConn(self.wfile)
        for line in self.rfile:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            op = msg.get("op")
            if op == "ping":
                conn.send({"status": PROXY.status, "error": PROXY.error})
            elif op == "stats":
                conn.send({"status": PROXY.status, "error": PROXY.error, **PROXY.stats})
            elif PROXY.status != "ready":
                conn.send({"id": msg.get("id"), "status": "error", "error": f"proxy {PROXY.status}"})
            else:
                PROXY.arrive(msg, conn)


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    os.makedirs("/policy", exist_ok=True)
    if os.path.exists(POLICY_PATH):
        os.chmod(POLICY_PATH, 0o444)
    threading.Thread(target=PROXY.start, daemon=True).start()
    with Server(("0.0.0.0", PORT), Handler) as server:
        server.serve_forever()
