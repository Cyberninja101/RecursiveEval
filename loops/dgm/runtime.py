"""Loads a DGM agent's source in the loop process (sandbox side) and gives `improve` its tools."""
from __future__ import annotations

import re

from loops.adas import agent_base
from loops.adas.run_loop import forward_globals
from loops.dgm.validate import validate_agent_code


def load_agent(source: str) -> dict:
    """Exec the module in ONE namespace so top-level helpers/prompts are visible to forward/improve."""
    problems = validate_agent_code(source)
    if problems:
        raise ValueError("invalid agent source: " + "; ".join(problems))
    ns = forward_globals()
    exec(compile(source, "<agent>", "exec"), ns)
    return ns


def extract_code(text: str) -> str:
    """Module from a reply: first opening ```python fence to the LAST closing fence (agent sources contain
    fences inside their own prompts, so a lazy match would cut the module short). Whole reply if no fence."""
    text = text or ""
    m = re.search(r"```(?:python|py)?[ \t]*\n", text)
    end = text.rfind("```")
    body = text[m.end():end] if m and end > m.end() else text
    return body.strip() + "\n"


class ImproveContext:
    """What `improve()` may use. Every LLM call goes through the metering gateway (phase meta)."""

    def __init__(self, harness, meta, info: dict):
        self.h, self.meta, self.info = harness, meta, info
        self.train_tasks = info.get("args", {}).get("train_tasks", [])

    def chat(self, messages: list[dict], purpose: str = "selfimprove", temperature: float | None = None) -> str:
        r = agent_base._create(messages, temperature, purpose)
        return r.choices[0].message.content or ""

    extract_code = staticmethod(extract_code)
    validate = staticmethod(validate_agent_code)

    def evaluate(self, source: str, name: str = "") -> dict:
        """Paid: run `source`'s forward on the train tasks (charged to this step's meta budget)."""
        return self.meta.evaluate(source, name)

    def budget(self) -> dict:
        return self.meta.budget()
