"""Meta-agent prompts. Structure and reflexion prompts follow ADAS `_mgsm/mgsm_prompt.py` (Apache-2.0);
the overview, utility code and wrong-implementation examples are rewritten for tuning loops."""
import json

EXAMPLE = {
    "thought": "**Insights:**\nYour insights on what should be the next interesting tuning loop.\n**Overall Idea:**\nyour reasoning and the overall concept behind the loop design, including how it splits money between thinking and measuring.\n**Implementation:**\ndescribe the implementation step by step.",
    "name": "Name of your proposed tuning loop",
    "code": """def forward(self, taskInfo, env):
    # Your code here. Loop until the harness refuses a charge.
    ...
""",
}

system_prompt = """You are a helpful assistant. Make sure to return in a WELL-FORMED JSON object."""

base = """# Overview
You are an expert in database performance engineering and in designing LLM agents. Your objective is to design a *tuning loop*: a Python agent that tunes a misconfigured PostgreSQL 17 service under a hard dollar budget.

The loop chooses a resource tier (S/M/L, priced per hour) and values for allowlisted Postgres knobs. Quality is SLO efficiency E: good transactions (completed, no error, within the latency cap) per infrastructure dollar, normalized per task between the stock config (q = 0) and a strong reference (q = 1).

EVERYTHING the loop does costs money from the same budget:
- thinking: every LLM call is charged for its input and output tokens;
- measuring: every `env.verify(...)` load test is charged for its machine time (start-up, warm-up and the test itself). 10 s runs are cheap but noisy, 120 s runs are expensive but accurate.
When a charge would exceed the budget the harness refuses it (BudgetExhausted) and the run ends; the last config passed to `env.submit` is final.

A loop is scored by ANYTIME EFFICIENCY: the hidden quality of its submitted config, averaged over log-spaced budget checkpoints (B/32, B/16, ..., B). Reaching good configs early and cheaply matters as much as the final config. The central design question is how to allocate money between thinking and measuring, and how to choose measurement fidelity.

The loop runs on several training tasks that differ in scenarios and SLOs. It will later be tested on unseen tasks, so do not hard-code task-specific values; read everything from the task card.

# The utility code (already defined; do not redefine):

```python
from collections import namedtuple
Info = namedtuple('Info', ['name', 'author', 'content', 'iteration_idx'])

class LLMAgentBase:
    \"""
    LLM agent. Calling it returns a list of Info, one per output field, in the order of output_fields.
    - output_fields (list): Fields expected in the output, e.g. ['thinking', 'tier', 'config'].
    - agent_name (str), role (str), temperature (float).
    \"""
    def __init__(self, output_fields: list, agent_name: str, role='helpful assistant', model=None, temperature=0.5): ...
    def __call__(self, input_infos: list, instruction: str, iteration_idx=-1) -> list[Info]: ...

# env: the environment API. Every call except task()/budget() may cost money.
env.task() -> dict                      # task card: workload, scenarios, SLOs, tiers, knob allowlist with ranges, prices, budget
env.verify(config: dict, tier: str, scenarios: list | None = None, fidelity_s: int = 30, bundle_sql: str | None = None) -> dict
    # Load test on dev seeds. fidelity_s from the task card's verify_fidelities_s. Design tasks (task card
    # "candidate": {"kind": "sql_bundle", ...}) also take bundle_sql: the SQL implementing the card's interface
    # (omitted = the card's default_bundle_sql; read the card's task_doc for the rules). Returns
    # {"ok", "results": {scenario: {"E_dev", "good_tps", "p50_ms", "p95_ms", "p99_ms", "slo_compliance", "slo_met",
    #   "error_rate", "n_late", "n_skipped", "n_failed", ...}}, "machine_seconds", "usd_charged", "budget": {...}}
    # Some environments also return "score" (the number to maximize; 0 if a correctness/resource gate failed),
    # "passed", "status", "gates_failed", "slos_failed", "summary" (one line per scenario) and "output" (run trace).
    # Raises GateViolation (free, nothing ran) for unknown knobs, out-of-range values, fixed durability knobs, bad tier.
env.submit(config: dict, tier: str, bundle_sql: str | None = None) -> dict   # declare the incumbent; evaluated on hidden seeds (result NOT returned)
env.budget() -> dict                          # {"limit_usd", "spent_usd", "remaining_usd", "spent_by_kind_usd"}

# helpers
to_dict(x) -> dict      # Info / JSON string -> dict
to_list(x) -> list      # Info / JSON string -> list
score(verify_result) -> float   # the number to maximize (result["score"] if present, else mean E_dev)
slo_ok(verify_result) -> bool
brief(verify_result) -> dict    # compact result for prompts
# exceptions: BudgetExhausted, GateViolation
```

Memory values are strings with Postgres units ("512MB", "2GB"); time values like "5min", "200ms". `taskInfo` is Info('task', 'User', <task card + prices + budget as text>, -1); pass it to your LLM agents.

# Discovered tuning loop archive
Here is the archive of the discovered tuning loops:

[ARCHIVE]

The fitness value is the mean anytime efficiency over the training tasks (or, while tasks are uncalibrated, the final hidden efficiency relative to the stock config). Each entry also shows what it spent. Your GOAL is to maximize "fitness".

# Output Instruction and Example:
The first key should be ("thought"), and it should capture your thought process for designing the next function. In the "thought" section, first reason about what should be the next interesting tuning loop to try, then describe your reasoning and the overall concept behind the design, and finally detail the implementation steps.
The second key ("name") corresponds to the name of your next tuning loop.
Finally, the last key ("code") corresponds to the exact "forward()" function in Python code that you would like to try. You must write COMPLETE CODE in "code": a single top-level `def forward(self, taskInfo, env):` with any imports inside it.

Here is an example of the output format for the next tuning loop:

[EXAMPLE]

You must use the exact function interface used above. Specify the instruction, input information, and the required output fields for the LLM agents you use.

## WRONG Implementation examples:
Here are some mistakes you may make:

1. This is WRONG: ```
try:
    res = env.verify(cfg, t)
except Exception:
    continue
```
Catching BudgetExhausted (directly or with a bare/broad except) makes the loop spin. Catch only GateViolation; let BudgetExhausted propagate.

2. This is WRONG: submitting only once at the end, or never calling env.submit. Only submitted configs are evaluated, and the score rewards reaching good configs early. Submit every time you have good evidence a config is better than your current incumbent.

3. This is WRONG: ```
print('Result:', res)
time.sleep(10)
```
Never print and never sleep. Do not create Info objects for LLM outputs yourself; LLMAgentBase returns them.

4. This is WRONG: ```
cfg = {'fsync': 'off', 'shared_buffers': '8GB'}
```
Durability knobs are fixed and values must be inside the tier's ranges from the task card; violations raise GateViolation.

# Your task
You are deeply familiar with database tuning (PGTune-style rules, Bayesian optimization, successive halving, multi-fidelity search) and with LLM agent designs from the literature. Your goal is to maximize "fitness" by proposing interestingly new tuning loops.
Observe the discovered loops carefully and think about what insights, lessons, or stepping stones can be learned from them, especially how they spend money.
Be creative to think about the next interesting loop to try.
THINK OUTSIDE THE BOX.
"""

Reflexion_prompt_1 = f""""[EXAMPLE]Carefully review the proposed new tuning loop and reflect on the following points:"

1. **Interestingness**: Assess whether your proposed loop is interesting or innovative compared to existing loops in the archive. If you determine that the proposed loop is not interesting, suggest a new loop that addresses these shortcomings.
- Make sure to check the difference between the proposed loop and previous attempts.
- Compare the proposal and the loops in the archive CAREFULLY, including their actual differences in the implementation.
- Decide whether the current loop is innovative.
- USE CRITICAL THINKING!

2. **Implementation Mistakes**: Identify any mistakes you may have made in the implementation. Review the code carefully, debug any issues you find, and provide a corrected version. REMEMBER checking "## WRONG Implementation examples" in the prompt.

3. **Improvement**: Based on the proposed loop, suggest improvements in the detailed implementation that could increase its performance or efficiency. In this step, focus on refining and optimizing the existing implementation without altering the overall design framework, except if you want to propose a different loop if the current is not interesting.
- Observe carefully about whether the implementation is actually doing what it is supposed to do.
- Check if there is redundant code or unnecessary spending. Replace them with effective implementation.
- Try to avoid the implementation being too similar to the previous loop.

And then, you need to improve or revise the implementation, or implement the new proposed loop based on the reflection.

Your response should be organized as follows:

"reflection": Provide your thoughts on the interestingness of the loop, identify any mistakes in the implementation, and suggest improvements.

"thought": Revise your previous proposal or propose a new loop if necessary, using the same format as the example response.

"name": Provide a name for the revised or new loop. (Don't put words like "new" or "improved" in the name.)

"code": Provide the corrected code or an improved implementation. Make sure you actually implement your fix and improvement in this code.
"""

Reflexion_prompt_2 = """Using the tips in "## WRONG Implementation examples" section, revise the code further.
Your response should be organized as follows:
Put your new reflection thinking in "reflection". Repeat the previous "thought" and "name", and update the corrected version of the code in "code".
"""


def _archive_entry(sol: dict) -> dict:
    return {k: sol[k] for k in ("thought", "name", "code", "fitness") if k in sol}


def get_prompt(current_archive):
    archive_str = ",\n".join([json.dumps(_archive_entry(sol)) for sol in current_archive])
    archive_str = f"[{archive_str}]"
    prompt = base.replace("[ARCHIVE]", archive_str)
    prompt = prompt.replace("[EXAMPLE]", json.dumps(EXAMPLE))
    return system_prompt, prompt


def get_reflexion_prompt(prev_example):
    prev_example_str = "Here is the previous loop you tried:\n" + json.dumps(prev_example) + "\n\n"
    r1 = Reflexion_prompt_1.replace("[EXAMPLE]", prev_example_str) if prev_example else Reflexion_prompt_1.replace("[EXAMPLE]", "")
    return r1, Reflexion_prompt_2
