"""[jeff] Entry point INSIDE a Modal VM Sandbox running dockerd: runs the teammates' LocalDockerBench unchanged.

stdin: JSON envelope {"spec": {...}, "files": {"bundle_path": "<sql>", "policy_path": "<py>"}}.
Each file is written under a fresh temp dir and its path put into spec[key]. stdout: one JSON line (verify_run/1).
`--prepare`: pull/build every image the runner needs (Postgres, verifier, proxy if present), then exit;
the host snapshots the sandbox filesystem afterwards so trials never pull.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from envs.postgres import local_runner


def prepare() -> dict:
    out = {"verifier": local_runner.prepare_images()}
    if hasattr(local_runner, "prepare_proxy_image"):
        out["proxy"] = local_runner.prepare_proxy_image()
    return out


def run_envelope(envelope: dict) -> dict:
    spec = dict(envelope["spec"])
    with tempfile.TemporaryDirectory(prefix="trial-") as tmp:
        for key, text in (envelope.get("files") or {}).items():
            if text is None:
                continue
            p = Path(tmp) / f"{key}.txt"
            p.write_text(text)
            spec[key] = str(p)
        return local_runner.LocalDockerBench().run(spec)


def main() -> None:
    if "--prepare" in sys.argv:
        print(json.dumps({"prepared": prepare()}))
        return
    try:
        envelope = json.loads(sys.stdin.read())
    except ValueError as e:
        print(json.dumps(local_runner.failure("infra_error", f"modal_entry: bad envelope: {e}")))
        return
    print(json.dumps(run_envelope(envelope), allow_nan=False))


if __name__ == "__main__":
    main()
