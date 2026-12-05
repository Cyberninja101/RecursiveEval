import ast
import json
import random
import re

import httpx
import pytest

from envs.postgres.backends.fake import FakeBench
from harness.gateway import create_app
from harness.launchers import LocalProcessLauncher
from harness.orchestrator import Orchestrator
from harness.prices import PriceSheet
from loops.adas.tuner_archive import DESIGNS

MODEL = "anthropic/claude-opus-5-5"
FORMAT_RE = re.compile(r"Reply EXACTLY with the following JSON format\.\n(\{.*?\})\n", re.S)


def _fill(key: str, rng: random.Random):
    if key == "tier":
        return rng.choice(["M", "L"])
    if key == "config":
        return {"shared_buffers": rng.choice(["256MB", "512MB", "768MB"]), "max_wal_size": "4GB",
                "wal_compression": "lz4"}
    if key == "candidates":
        return [{"tier": "M", "config": _fill("config", rng)} for _ in range(4)]
    return f"{key} text"


class FakeLLM:
    """Scripted OpenAI-compatible upstream. Answers whatever JSON keys the prompt asks for."""

    def __init__(self, seed: int = 0, usage: bool = True, meta_codes: list[str] | None = None):
        self.rng = random.Random(seed)
        self.usage = usage
        self.calls = 0
        self.meta_codes = list(meta_codes or [])  # successive meta-agent answers' code; then the default

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        body = json.loads(request.content)
        msgs = body["messages"]
        system = next((m["content"] for m in msgs if m["role"] == "system"), "")
        m = FORMAT_RE.search(system)
        if m:
            content = {k: _fill(k, self.rng) for k in ast.literal_eval(m.group(1))}
        else:  # meta agent
            code = self.meta_codes.pop(0) if self.meta_codes else DESIGNS["propose_verify_refine"]["code"]
            content = {"reflection": "fine", "thought": "variant", "name": f"Variant {self.calls}", "code": code}
        text = json.dumps(content)
        prompt_tokens = len(json.dumps(msgs)) // 4
        data = {"id": f"chatcmpl-{self.calls}", "object": "chat.completion", "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                             "finish_reason": "stop"}]}
        if self.usage:
            data["usage"] = {"prompt_tokens": prompt_tokens, "completion_tokens": len(text) // 4,
                             "total_tokens": prompt_tokens + len(text) // 4,
                             "prompt_tokens_details": {"cached_tokens": prompt_tokens // 2}}
        return httpx.Response(200, json=data)


@pytest.fixture
def prices():
    return PriceSheet.load()


@pytest.fixture
def fake_llm():
    return FakeLLM()


@pytest.fixture
def orch(tmp_path, prices):
    return Orchestrator(tmp_path / "runs", prices, FakeBench(), LocalProcessLauncher(allow_unsafe=True),
                        hidden_salt="test-salt", run_timeout_s=120)


@pytest.fixture
def app(orch, fake_llm):
    upstream = httpx.Client(transport=httpx.MockTransport(fake_llm), base_url="http://upstream")
    return create_app(orch, upstream)
