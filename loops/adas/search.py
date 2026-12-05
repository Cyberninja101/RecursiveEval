"""Improver = ADAS Meta Agent Search over tuning loops. One improver run = one RSI generation.

Ported from ADAS `_mgsm/search.py::search()` (Apache-2.0). Changes (see NOTICE.md): candidates are
evaluated by the harness on train tasks (charged to meta), statically checked before paying, the
search stops on meta-budget exhaustion, and the best candidate is reported as loop_{g+1}.
"""
from __future__ import annotations

import json
import sys
import traceback

from harness.client import BudgetExhausted, Harness, Meta
from loops.adas import agent_base
from loops.adas.agent_base import get_json_response_from_gpt_reflect
from loops.adas.prompts import get_prompt, get_reflexion_prompt
from loops.adas.tuner_archive import get_init_archive
from loops.adas.validate import validate_forward_code

DEFAULT_MODEL = "anthropic/claude-opus-5.5"


def fitness_str(r: dict) -> str:
    if r.get("status") != "done" or r.get("fitness") is None:
        return f"failed: {r.get('error', 'no fitness')}"
    runs = "; ".join(f"{x['task_id']}: spent ${x['spent_usd']:.3f}, exit {x['exit_code']}" for x in r.get("runs", []))
    return f"{r['fitness']:.4f} ({r.get('basis')}); {runs}"


def all_crashed(r: dict) -> bool:
    runs = r.get("runs") or []
    return bool(runs) and all(x.get("exit_code") not in (0, None) for x in runs)


def evaluate(meta: Meta, sol: dict) -> dict:
    r = meta.evaluate(sol["code"], sol.get("name", ""))
    sol["fitness"] = fitness_str(r)
    sol["_fitness"] = r.get("fitness") if r.get("status") == "done" else None
    return r


def search(meta: Meta, args: dict, archive: list[dict]) -> list[dict]:
    """Mutates `archive` in place, so progress survives a BudgetExhausted mid-search."""
    model = args.get("meta_model") or args.get("model", DEFAULT_MODEL)
    n_candidates = int(args.get("n_candidates", 5))
    debug_max = int(args.get("debug_max", 1))

    if args.get("evaluate_initial", True):
        for solution in archive:
            solution["generation"] = "initial"
            print(f"============Initial Archive: {solution['name']}=================", flush=True)
            evaluate(meta, solution)

    for n in range(n_candidates):
        print(f"============Candidate {n + 1}=================", flush=True)
        system_prompt, prompt = get_prompt(archive)
        msg_list = [{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}]
        try:
            next_solution = get_json_response_from_gpt_reflect(msg_list, model, purpose="meta:propose")
            Reflexion_prompt_1, Reflexion_prompt_2 = get_reflexion_prompt(archive[-1] if n > 0 else None)
            # Reflexion 1
            msg_list.append({"role": "assistant", "content": json.dumps(next_solution)})
            msg_list.append({"role": "user", "content": Reflexion_prompt_1})
            next_solution = get_json_response_from_gpt_reflect(msg_list, model, purpose="meta:reflect1")
            # Reflexion 2
            msg_list.append({"role": "assistant", "content": json.dumps(next_solution)})
            msg_list.append({"role": "user", "content": Reflexion_prompt_2})
            next_solution = get_json_response_from_gpt_reflect(msg_list, model, purpose="meta:reflect2")
        except BudgetExhausted:
            raise
        except (ValueError, AssertionError, KeyError, TypeError) as e:
            print(f"During LLM generate new solution: {e}", flush=True)
            continue

        result = None
        for attempt in range(debug_max + 1):
            code = str(next_solution.get("code", ""))
            problems = validate_forward_code(code)  # free, nothing executed
            if not problems:
                result = evaluate(meta, next_solution)  # paid: full runs on train tasks
                if result.get("status") == "done" and not all_crashed(result):
                    break
                err = result.get("error") or "every train-task run crashed (see per-run exit codes)"
            else:
                err = "static check failed: " + "; ".join(problems)
            if attempt == debug_max:
                break
            msg_list.append({"role": "assistant", "content": json.dumps(next_solution)})
            msg_list.append({"role": "user", "content": (
                f"Error during evaluation:\n{err}\nCarefully consider where you went wrong in your latest "
                "implementation. Using insights from previous attempts, try to debug the current code to implement "
                "the same thought. Repeat your previous thought in 'thought', and put your thinking for debugging "
                "in 'debug_thought'")})
            try:
                next_solution = get_json_response_from_gpt_reflect(msg_list, model, purpose="meta:debug")
            except (ValueError, AssertionError, KeyError, TypeError) as e:
                print(f"During LLM debug: {e}", flush=True)
                break
        if result is None:
            continue
        next_solution["generation"] = n + 1
        next_solution.pop("debug_thought", None)
        next_solution.pop("reflection", None)
        archive.append(next_solution)
    return archive


def main() -> int:
    h = Harness()
    args = h.info().get("args") or {}
    agent_base.configure(h, model=args.get("meta_model") or args.get("model", DEFAULT_MODEL),
                         max_tokens=args.get("meta_max_tokens", 8192),
                         send_temperature=args.get("send_temperature", False), json_mode=args.get("json_mode", False),
                         extra_body=args.get("extra_body"))
    meta = Meta(h)
    archive = get_init_archive(args.get("seed_designs"))
    status = "finished"
    try:
        search(meta, args, archive)
    except BudgetExhausted as e:
        status = f"meta budget exhausted: {e}"
    except Exception:
        traceback.print_exc()
        status = "crashed"
    scored = [s for s in archive if s.get("_fitness") is not None]
    if scored:
        best = max(scored, key=lambda s: s["_fitness"])
        try:
            meta.report(best["code"], best["name"], best["_fitness"])
        except Exception:
            traceback.print_exc()
    print(json.dumps({"improver_status": status, "n_archive": len(archive)}), flush=True)
    return 0 if status != "crashed" else 1


if __name__ == "__main__":
    sys.exit(main())
