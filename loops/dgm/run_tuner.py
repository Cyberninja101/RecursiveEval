"""Task-run entrypoint for DGM agents: load the agent module, run its `forward` on this task."""
from __future__ import annotations

import json
import sys
import traceback

from harness.client import BudgetExhausted, Env, Harness
from loops.adas import agent_base
from loops.adas.agent_base import AgentSystem, Info
from loops.adas.run_loop import DEFAULT_MODEL, render_task
from loops.dgm.runtime import load_agent


def main() -> int:
    h = Harness()
    info = h.info()
    args = info.get("args") or {}
    agent_base.configure(h, model=args.get("model", DEFAULT_MODEL), max_tokens=args.get("max_tokens", 4096),
                         send_temperature=args.get("send_temperature", False), json_mode=args.get("json_mode", False),
                         extra_body=args.get("extra_body"))
    env = Env(h)
    view = env.task()
    try:
        setattr(AgentSystem, "forward", load_agent(info["loop_code"])["forward"])
        AgentSystem().forward(Info("task", "User", render_task(view), -1), env)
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
