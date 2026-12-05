"""[jeff] Modal backend for the teammates' LocalDockerBench: one Modal VM Sandbox per trial, dockerd inside.

Why: trials on the laptop share its CPU with each other and with everything else (noise). Each trial here gets a
dedicated VM (cpu request == limit) and runs the SAME runner (envs/postgres/local_runner.py) with its per-container
--cpus/--memory limits, Docker bridge networking (postgres / verifier / proxy), and result schema.

Images: a one-time "prepare" sandbox pulls Postgres and builds the verifier (and proxy) images, then its filesystem
(including /var/lib/docker) is snapshotted. Trials boot from that snapshot, so no trial pulls from Docker Hub. The
snapshot id is cached in runs/_modal/snapshots.json under a fingerprint of every file the runner's images hash.
Code (envs/) is attached at trial start, so harness-side edits never need a rebuild unless the images change.

Cost control: every sandbox is tagged {"allocbench": "trial"} and has a hard timeout; `terminate_all()` kills strays.
machine_seconds in the result is the runner's own (after images are ready), as locally; result["modal"] carries the
sandbox's real wall time (boot included) for the real-$ estimate.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from pathlib import Path

from envs.postgres import local_runner

ENVS_DIR = Path(__file__).resolve().parents[2]          # repo/envs
REPO_ROOT = ENVS_DIR.parent
CACHE = REPO_ROOT / "runs" / "_modal" / "snapshots.json"
PROXY_SPEC = getattr(local_runner, "PROXY_SPEC", {"vcpu": 2, "mem_mib": 1024})
TAG = {"allocbench": "trial"}
VCPU_PER_CORE = float(os.environ.get("ALLOCBENCH_MODAL_VCPU_PER_CORE", "2"))  # Modal cpu= counts physical cores


def images_fingerprint() -> str:
    """Hash of everything the runner's images depend on (mirrors local_runner.prepare_images + proxy files)."""
    pg = local_runner.POSTGRES_DIR
    files = ["local_bench/Dockerfile", "local_bench/worker.py", "bench/pglog.py", "local_bench/Dockerfile.proxy"]
    files += sorted(str(p.relative_to(pg)) for p in (pg / "tasks").rglob("*")
                    if p.is_file() and "__pycache__" not in p.parts)
    h = hashlib.sha256(local_runner.POSTGRES_IMAGE.encode())
    for f in files:
        if (pg / f).exists():
            h.update(f.encode())
            h.update((pg / f).read_bytes())
    return h.hexdigest()[:16]


class ModalDockerBench:
    def __init__(self, app_name: str = "allocbench", region: str | None = None,
                 spare_vcpu: int = 2, spare_mib: int = 2048, boot_timeout_s: int = 300):
        import modal  # optional dependency

        self.modal = modal
        self.app = modal.App.lookup(app_name, create_if_missing=True)
        self.region = region or os.environ.get("ALLOCBENCH_MODAL_REGION") or None
        self.spare_vcpu, self.spare_mib, self.boot_timeout_s = spare_vcpu, spare_mib, boot_timeout_s
        self._lock = threading.Lock()
        self._snapshot = None

    # ---- images -------------------------------------------------------------------------------------------
    def _with_code(self, image):
        return image.add_local_dir(str(ENVS_DIR), "/app/envs", ignore=["**/__pycache__", "**/*.pyc"])

    def _base(self):
        m = self.modal
        return (m.Image.from_registry("ubuntu:24.04")
                .env({"DEBIAN_FRONTEND": "noninteractive", "PYTHONPATH": "/app", "PYTHONDONTWRITEBYTECODE": "1"})
                .apt_install("docker.io", "python3", "ca-certificates"))

    def _create(self, image, vcpu: float, mib: int, timeout_s: int, tags: dict | None = None):
        cores = max(1, math.ceil(vcpu / VCPU_PER_CORE))
        sb = self.modal.Sandbox.create(
            "dockerd", app=self.app, image=image, runtime="vm", workdir="/app",
            cpu=(cores, cores), memory=(mib, mib), timeout=timeout_s, region=self.region,
            readiness_probe=self.modal.Probe.with_exec("docker", "info", interval_ms=500),
            tags={**TAG, **(tags or {})})
        sb.wait_until_ready(timeout=self.boot_timeout_s)
        return sb, cores

    def snapshot_image(self):
        """Snapshot with Postgres/verifier/proxy images inside /var/lib/docker (built once per fingerprint)."""
        with self._lock:
            if self._snapshot is not None:
                return self._snapshot
            key = images_fingerprint()
            cache = json.loads(CACHE.read_text()) if CACHE.exists() else {}
            if key in cache:
                self._snapshot = self.modal.Image.from_id(cache[key]["image_id"])
                return self._snapshot
            t0 = time.time()
            sb, _ = self._create(self._with_code(self._base()), vcpu=4, mib=4096, timeout_s=1800,
                                 tags={"role": "prepare"})
            try:
                p = sb.exec("python3", "-m", "envs.postgres.modal_entry", "--prepare", workdir="/app", timeout=1500)
                out, err = p.stdout.read(), p.stderr.read()
                if p.wait() != 0:
                    raise RuntimeError(f"modal prepare failed: {err[-1500:]}")
                image = sb.snapshot_filesystem(timeout=600)
            finally:
                sb.terminate()
            cache[key] = {"image_id": image.object_id, "prepared": out.strip()[-500:],
                          "built_s": round(time.time() - t0, 1), "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            CACHE.write_text(json.dumps(cache, indent=2))
            self._snapshot = image
            return image

    # ---- trials -------------------------------------------------------------------------------------------
    def run(self, spec: dict) -> dict:
        spec = dict(spec)
        files = {}
        for key in ("bundle_path", "policy_path"):
            if spec.get(key):
                try:
                    files[key] = Path(spec.pop(key)).read_text()
                except OSError as e:
                    return local_runner.failure("artifact_error", f"cannot read {key}: {e}")
        inner = [spec["tier_spec"], spec["loadgen_spec"]] + ([PROXY_SPEC] if "policy_path" in files else [])
        vcpu = sum(x["vcpu"] for x in inner) + self.spare_vcpu
        mib = sum(x["mem_mib"] for x in inner) + self.spare_mib
        t0 = time.time()
        sb = None
        try:
            image = self._with_code(self.snapshot_image())
            sb, cores = self._create(image, vcpu, mib, timeout_s=int(spec.get("timeout_s", 600)) + 600,
                                     tags={"role": "trial"})
            boot_s = time.time() - t0
            p = sb.exec("python3", "-m", "envs.postgres.modal_entry", workdir="/app",
                        timeout=int(spec.get("timeout_s", 600)) + 300)
            p.stdin.write(json.dumps({"spec": spec, "files": files}))
            p.stdin.write_eof()
            p.stdin.drain()
            out, err = p.stdout.read(), p.stderr.read()
            p.wait()
            lines = [l for l in out.splitlines() if l.startswith("{")]
            if not lines:
                return local_runner.failure("infra_error", f"modal: no runner output; stderr: {err[-1500:]}")
            result = json.loads(lines[-1])
            result["modal"] = {"sandbox_id": sb.object_id, "cores": cores, "mem_mib": mib,
                               "boot_s": round(boot_s, 1), "wall_s": round(time.time() - t0, 1)}
            return result
        except Exception as e:  # noqa: BLE001 - any Modal/transport failure is infra, never the candidate's fault
            return local_runner.failure("infra_error", f"modal: {type(e).__name__}: {str(e)[:500]}")
        finally:
            if sb is not None:
                try:
                    sb.terminate()
                except Exception:  # noqa: BLE001
                    pass


def terminate_all(app_name: str = "allocbench") -> int:
    """Kill every tagged allocbench sandbox (strays after an interrupt). Returns how many were terminated."""
    import modal

    app = modal.App.lookup(app_name, create_if_missing=True)
    n = 0
    for sb in modal.Sandbox.list(app_id=app.app_id, tags=TAG):
        sb.terminate()
        n += 1
    return n
