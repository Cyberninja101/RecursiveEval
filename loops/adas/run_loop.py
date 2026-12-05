"""Task-run entrypoint: run one ADAS-style tuning loop (`forward(self, taskInfo, env)`) against the env API.

Started by the harness inside the loop sandbox with ALLOCBENCH_GATEWAY_URL / ALLOCBENCH_RUN_KEY.
Exit code 0 = loop returned or budget exhausted; 1 = loop crashed.
"""
from __future__ import annotations

import json
import sys
import traceback

from harness.client import BudgetExhausted, Env, GateViolation, Harness
from loops.adas import agent_base, helpers
from loops.adas.agent_base import AgentSystem, Info, LLMAgentBase

DEFAULT_MODEL = "anthropic/claude-opus-5.5"


def forward_globals() -> dict:
    return {
        "__builtins__": __builtins__, "LLMAgentBase": LLMAgentBase, "Info": Info,
        "BudgetExhausted": BudgetExhausted, "GateViolation": GateViolation, "json": json,
        "to_dict": helpers.to_dict, "to_list": helpers.to_list, "score": helpers.score,
        "slo_ok": helpers.slo_ok, "brief": helpers.brief,
    }


def load_forward(code: str):
    # same mechanism as ADAS evaluate_forward_fn: exec, expect exactly one callable
    namespace: dict = {}
    exec(code, forward_globals(), namespace)
    names = list(namespace.keys())
    if len(names) != 1:
        raise AssertionError(f"{len(names)} things in namespace. Please only provide 1")
    func = namespace[names[0]]
    if not callable(func):
        raise AssertionError(f"{func} is not callable")
    return func


def render_task(view: dict) -> str:
    return ("Tune this PostgreSQL service. Task card, prices and budget (JSON):\n"
            + json.dumps(view, indent=1, default=str))


def main() -> int:
    h = Harness()
    info = h.info()
    args = info.get("args") or {}
    agent_base.configure(h, model=args.get("model", DEFAULT_MODEL), max_tokens=args.get("max_tokens", 4096),
                         send_temperature=args.get("send_temperature", False), json_mode=args.get("json_mode", False),
                         extra_body=args.get("extra_body"))
    env = Env(h)
    view = env.task()
    setattr(AgentSystem, "forward", load_forward(info["loop_code"]))
    task_info = Info("task", "User", render_task(view), -1)
    try:
        AgentSystem().forward(task_info, env)
        status = "returned"
    except BudgetExhausted as e:
        status = f"budget_exhausted: {e}"
    except Exception:
        traceback.print_exc()
        print(json.dumps({"loop_status": "crashed"}))
        return 1
    print(json.dumps({"loop_status": status}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
