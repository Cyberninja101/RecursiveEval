"""Where loop code runs. The loop process sees only ALLOCBENCH_* env vars (no provider keys)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from harness import REPO_ROOT


class LocalProcessLauncher:
    """UNSAFE: no isolation. LLM-written loop code runs on this machine as your user and can read
    the run directory (incl. hidden results). For tests and scripted-LLM dev runs only."""

    def __init__(self, allow_unsafe: bool = False):
        if not allow_unsafe:
            raise RuntimeError("LocalProcessLauncher has no isolation; pass allow_unsafe=True "
                               "(tests / scripted LLMs only). Use the Modal launcher for real loops.")

    def start(self, module: str, env: dict, log_path: Path) -> "LocalHandle":
        base = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(REPO_ROOT), "PYTHONUNBUFFERED": "1",
                "HOME": tempfile.mkdtemp(prefix="allocbench-loop-")}
        log = open(log_path, "w")
        p = subprocess.Popen([sys.executable, "-m", module], env={**base, **env}, cwd=str(REPO_ROOT),
                             stdout=log, stderr=subprocess.STDOUT)
        return LocalHandle(p, log)


class LocalHandle:
    def __init__(self, p: subprocess.Popen, log):
        self.p, self.log = p, log

    def wait(self, timeout: float) -> int | None:
        try:
            return self.p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        finally:
            if self.p.poll() is not None:
                self.log.close()

    def kill(self) -> None:
        self.p.kill()
        self.p.wait()
        self.log.close()


class ModalLoopLauncher:
    """Loop in a Modal Sandbox whose outbound network is limited to the gateway host.
    UNTESTED (no Modal account linked yet). `outbound_domain_allowlist` is documented but deprecated
    in favor of `outbound_policy=modal.OutboundRoute...`; switch once verified."""

    def __init__(self, app_name: str = "allocbench", cpu: float = 1.0, memory_mib: int = 2048,
                 timeout_s: int = 4 * 3600):
        import modal

        self.modal = modal
        self.app = modal.App.lookup(app_name, create_if_missing=True)
        self.image = (modal.Image.debian_slim(python_version="3.12")
                      .pip_install("httpx", "openai", "backoff")
                      .add_local_python_source("harness", "loops"))
        self.cpu, self.memory, self.timeout_s = cpu, memory_mib, timeout_s

    def start(self, module: str, env: dict, log_path: Path) -> "ModalHandle":
        host = urlparse(env["ALLOCBENCH_GATEWAY_URL"]).hostname
        sb = self.modal.Sandbox.create(
            "python", "-m", module, app=self.app, image=self.image, env=env,
            cpu=self.cpu, memory=self.memory, timeout=self.timeout_s,
            outbound_domain_allowlist=[host],
        )
        return ModalHandle(sb, log_path)


class ModalHandle:
    def __init__(self, sb, log_path: Path):
        self.sb, self.log_path = sb, log_path

    def wait(self, timeout: float) -> int | None:
        self.sb.wait(raise_on_termination=False)  # bounded by the sandbox's own timeout
        Path(self.log_path).write_text(self.sb.stdout.read() + self.sb.stderr.read())
        return self.sb.returncode

    def kill(self) -> None:
        self.sb.terminate()


def get_launcher(name: str, **kw):
    if name == "local":
        return LocalProcessLauncher(**kw)
    if name == "modal":
        return ModalLoopLauncher(**kw)
    raise ValueError(f"unknown launcher {name!r}")
