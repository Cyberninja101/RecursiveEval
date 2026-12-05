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


class DockerLoopLauncher:
    """Loop process in a throwaway local container (dev sandbox until Modal is linked).
    Mounts ONLY harness/ and loops/ read-only (no .env.local, no runs/ with hidden results); read-only root,
    tmpfs /tmp, no capabilities, CPU/memory caps. Reaches the gateway via host.docker.internal.
    Not a network sandbox: the container can reach the internet (it holds no provider keys)."""

    IMAGE = "allocbench-loop:py312-v1"
    DOCKERFILE = "FROM python:3.12-slim\nRUN pip install --no-cache-dir 'httpx>=0.27' 'openai>=1.40' 'backoff>=2.2'\n"

    def __init__(self, cpus: float = 1.0, memory: str = "1g", gateway_host: str = "host.docker.internal"):
        self.cpus, self.memory, self.gateway_host = cpus, memory, gateway_host
        if subprocess.run(["docker", "image", "inspect", self.IMAGE], capture_output=True).returncode:
            subprocess.run(["docker", "build", "-t", self.IMAGE, "-"], input=self.DOCKERFILE, text=True, check=True,
                           capture_output=True, timeout=900)

    def start(self, module: str, env: dict, log_path: Path) -> "DockerHandle":
        import uuid
        env = dict(env)
        u = urlparse(env["ALLOCBENCH_GATEWAY_URL"])
        if u.hostname in ("127.0.0.1", "localhost", "0.0.0.0"):
            env["ALLOCBENCH_GATEWAY_URL"] = u._replace(netloc=f"{self.gateway_host}:{u.port}").geturl()
        name = f"allocbench-loop-{uuid.uuid4().hex[:12]}"
        cmd = ["docker", "run", "--rm", "--name", name, "--label", "allocbench.loop=1",
               "--cpus", str(self.cpus), "--memory", self.memory, "--pids-limit", "256",
               "--read-only", "--tmpfs", "/tmp:rw,size=256m", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "-v", f"{REPO_ROOT / 'harness'}:/app/harness:ro", "-v", f"{REPO_ROOT / 'loops'}:/app/loops:ro",
               "-w", "/app", "-e", "PYTHONPATH=/app", "-e", "PYTHONUNBUFFERED=1", "-e", "PYTHONDONTWRITEBYTECODE=1",
               "-e", "HOME=/tmp"]
        for k, v in env.items():
            cmd += ["-e", f"{k}={v}"]
        log = open(log_path, "w")
        p = subprocess.Popen(cmd + [self.IMAGE, "python", "-m", module], stdout=log, stderr=subprocess.STDOUT)
        return DockerHandle(p, log, name)


class DockerHandle(LocalHandle):
    def __init__(self, p, log, name: str):
        super().__init__(p, log)
        self.name = name

    def kill(self) -> None:
        subprocess.run(["docker", "kill", self.name], capture_output=True)
        super().kill()


def get_launcher(name: str, **kw):
    if name == "local":
        return LocalProcessLauncher(**kw)
    if name == "docker":
        return DockerLoopLauncher(**kw)
    if name == "modal":
        return ModalLoopLauncher(**kw)
    raise ValueError(f"unknown launcher {name!r}")
