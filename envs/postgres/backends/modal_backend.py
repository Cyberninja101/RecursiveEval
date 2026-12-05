"""Modal Sandbox bench backend. UNTESTED (no Modal account linked yet).

Verified against Modal docs (2026-12-05): Sandbox.create(*cmd, app, image, cpu=(req, limit),
memory=(req, limit) [MiB], block_network, timeout); cpu counts PHYSICAL cores (1 core = 2 vCPU).
Unverified assumptions, check on first run:
- Image.from_registry(..., add_python=...) keeps the postgres image's PATH (pg_ctl, pgbench, gosu).
- sandbox.stdout.read() after sandbox.wait(raise_on_termination=False).
- Default (gVisor) runtime fsync overhead: measure in the noise spike before trusting numbers.
"""
from __future__ import annotations

import json
import time

from envs.postgres.family import BENCH_DIR

APP_NAME = "allocbench"


class ModalBench:
    def __init__(self, app_name: str = APP_NAME, base_image: str = "postgres:17", add_python: str = "3.12"):
        import modal  # lazy: optional dependency

        self.modal = modal
        self.app = modal.App.lookup(app_name, create_if_missing=True)
        self.base_image, self.add_python = base_image, add_python
        self._images: dict[int, object] = {}

    def image(self, scale: int):
        if scale not in self._images:
            m = self.modal
            self._images[scale] = (
                m.Image.from_registry(self.base_image, add_python=self.add_python)
                .env({"PGDATA_BENCH": "/pgdata"})
                .run_commands(
                    "mkdir -p /pgdata && chown postgres:postgres /pgdata",
                    "gosu postgres initdb -D /pgdata --auth=trust >/dev/null",
                    "gosu postgres pg_ctl -D /pgdata -w -l /tmp/init.log start"
                    " && gosu postgres createdb bench"
                    f" && gosu postgres pgbench -i -q -s {scale} bench"
                    " && gosu postgres pg_ctl -D /pgdata -w stop",
                )
                .add_local_dir(str(BENCH_DIR), "/bench")
            )
        return self._images[scale]

    def run(self, spec: dict) -> dict:
        ts, lg = spec["tier_spec"], spec["loadgen_spec"]
        cores = (ts["vcpu"] + lg["vcpu"]) / 2  # Modal cpu = physical cores
        mem = ts["mem_mib"] + lg["mem_mib"]
        t0 = time.monotonic()
        sb = self.modal.Sandbox.create(
            "gosu", "postgres", "python", "/bench/bench_runner.py", "--spec", json.dumps(spec),
            app=self.app, image=self.image(spec["scale"]),
            cpu=(cores, cores), memory=(mem, mem),
            block_network=True, timeout=int(spec["timeout_s"]) + 5,
        )
        sb.wait(raise_on_termination=False)
        out = sb.stdout.read()
        lines = [l for l in out.splitlines() if l.startswith("{")]
        if not lines:
            return {"ok": False, "scenarios": {}, "errors": ["no runner output", sb.stderr.read()[-2000:]],
                    "invariant": None, "machine_seconds": time.monotonic() - t0}
        return json.loads(lines[-1])
