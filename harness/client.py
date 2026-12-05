"""Loop-side client. Shipped into loop sandboxes: depends only on httpx (+ openai for llm()).

A loop gets two env vars and nothing else: ALLOCBENCH_GATEWAY_URL and ALLOCBENCH_RUN_KEY.
All LLM calls and all measurements go through the gateway, which meters them.
"""
from __future__ import annotations

import os
import time

import httpx


class BudgetExhausted(Exception):
    """The harness refused a charge: the run (or its parent meta budget) is out of money."""


class GateViolation(Exception):
    """Config/tier/request rejected by a gate (G3/G4) before anything ran. Nothing charged."""


class HarnessError(Exception):
    pass


def _check(r: httpx.Response) -> dict:
    if r.status_code == 402:
        raise BudgetExhausted(r.json().get("error", {}).get("message", "budget exhausted"))
    if r.status_code == 422:
        raise GateViolation(r.json().get("detail"))
    if r.status_code >= 400:
        raise HarnessError(f"{r.status_code}: {r.text[:1000]}")
    return r.json()


class Harness:
    def __init__(self, base_url: str | None = None, key: str | None = None):
        self.base_url = (base_url or os.environ["ALLOCBENCH_GATEWAY_URL"]).rstrip("/")
        self.key = key or os.environ["ALLOCBENCH_RUN_KEY"]
        self.http = httpx.Client(base_url=self.base_url, headers={"Authorization": f"Bearer {self.key}"},
                                 timeout=httpx.Timeout(7200, connect=30))

    def get(self, path: str) -> dict:
        return _check(self.http.get(path))

    def post(self, path: str, body: dict) -> dict:
        return _check(self.http.post(path, json=body))

    def info(self) -> dict:
        return self.get("/run/info")

    def openai(self, **kw):
        """OpenAI-compatible client pointed at the metering gateway."""
        import openai

        return openai.OpenAI(base_url=self.base_url + "/v1", api_key=self.key,
                             max_retries=kw.pop("max_retries", 2), timeout=kw.pop("timeout", 3600), **kw)


class Env:
    """The environment API a tuning loop sees (README 'Loop contract')."""

    def __init__(self, harness: Harness):
        self.h = harness

    def task(self) -> dict:
        return self.h.get("/env/task")

    def verify(self, config: dict, tier: str, scenarios: list[str] | None = None, fidelity_s: int = 30,
               edits: list[dict] | None = None, bundle_sql: str | None = None, policy_py: str | None = None) -> dict:
        """`bundle_sql`: SQL design tasks only (omitted = the card's default bundle). `policy_py`: scheduling-policy
        tasks only (omitted = the card's default policy). `edits` is provisional."""
        body = {"config": config, "tier": tier, "scenarios": scenarios, "fidelity_s": fidelity_s}
        if edits is not None:
            body["edits"] = edits
        if bundle_sql is not None:
            body["bundle_sql"] = bundle_sql
        if policy_py is not None:
            body["policy_py"] = policy_py
        return self.h.post("/env/verify", body)

    def submit(self, config: dict, tier: str, edits: list[dict] | None = None, bundle_sql: str | None = None,
               policy_py: str | None = None) -> dict:
        body = {"config": config, "tier": tier}
        if edits is not None:
            body["edits"] = edits
        if bundle_sql is not None:
            body["bundle_sql"] = bundle_sql
        if policy_py is not None:
            body["policy_py"] = policy_py
        return self.h.post("/env/submit", body)

    def budget(self) -> dict:
        return self.h.get("/env/budget")


class Meta:
    """The improver's API: evaluate a candidate loop on train tasks (charged to meta)."""

    def __init__(self, harness: Harness):
        self.h = harness

    def evaluate(self, code: str, name: str = "", poll_s: float = 1.0) -> dict:
        job = self.h.post("/meta/evaluate", {"code": code, "name": name})
        while True:
            r = self.h.get(f"/meta/evaluate/{job['job_id']}")
            if r["status"] in ("done", "error"):
                if r.get("budget_exhausted"):
                    raise BudgetExhausted(r.get("error", "meta budget exhausted"))
                return r
            time.sleep(poll_s)

    def budget(self) -> dict:
        return self.h.get("/meta/budget")

    def report(self, code: str, name: str, fitness: float | None) -> dict:
        """Declare this improver run's output loop (loop_{g+1})."""
        return self.h.post("/meta/result", {"code": code, "name": name, "fitness": fitness})
