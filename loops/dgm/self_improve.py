"""One DGM self-improve step, run in the loop sandbox as a meta-phase run.
Ported from DGM `self_improve_step.py` (Apache-2.0, see NOTICE.md):
1. diagnose_problem: the harness-built (fixed) diagnosis prompt -> JSON -> problem statement (3 attempts);
2. self-modify: exec the PARENT agent's own `improve()` on its own source + the problem statement;
3. report the child source to the harness (/meta/result). The harness checks, evaluates and archives it."""
from __future__ import annotations

import json
import sys
import traceback

from harness.client import BudgetExhausted, Harness, Meta
from loops.adas import agent_base
from loops.adas.agent_base import extract_json
from loops.dgm import prompts
from loops.dgm.runtime import ImproveContext, load_agent

DEFAULT_MODEL = "anthropic/claude-opus-5.5"


def diagnose(ctx: ImproveContext, args: dict, max_attempts: int = 3):
    msgs = [{"role": "system", "content": args["diagnose_system"]}, {"role": "user", "content": args["diagnose_prompt"]}]
    for attempt in range(max_attempts):
        try:
            diag = extract_json(ctx.chat(msgs, purpose="selfimprove:diagnose"))
            return diag, prompts.get_problem_description_prompt(diag)
        except BudgetExhausted:
            raise
        except Exception as e:  # most likely no JSON in the response (same retry as DGM)
            print(f"diagnosis attempt {attempt + 1} failed: {type(e).__name__}: {e}", flush=True)
    return None, None


def main() -> int:
    h = Harness()
    info = h.info()
    args = info.get("args") or {}
    agent_base.configure(h, model=args.get("model", DEFAULT_MODEL), max_tokens=args.get("max_tokens", 8192),
                         send_temperature=args.get("send_temperature", False),
                         extra_body=args.get("extra_body"))
    ctx = ImproveContext(h, Meta(h), info)
    try:
        diag, problem = diagnose(ctx, args)
        if diag is None:
            h.post("/meta/result", {"code": None, "name": "", "error": "diagnosis failed"})
            print(json.dumps({"step_status": "diagnosis_failed"}))
            return 1
        print("PROBLEM STATEMENT\n" + problem, flush=True)
        parent = load_agent(args["parent_source"])
        child = parent["improve"](args["parent_source"], problem, ctx)
        h.post("/meta/result", {"code": child, "name": args.get("child_id", ""), "diagnosis": diag,
                                "problem_statement": problem})
        status = "returned"
    except BudgetExhausted as e:
        status = f"budget_exhausted: {e}"
    except Exception:
        traceback.print_exc()
        print(json.dumps({"step_status": "crashed"}))
        return 1
    print(json.dumps({"step_status": status}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
