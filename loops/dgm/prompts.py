"""Fixed (harness-owned, never self-modified) diagnosis prompts. Ported from DGM
`prompts/self_improvement_prompt.py` (Apache-2.0); see NOTICE.md."""

agent_summary = """# Agent Summary

- **Agent**: one Python module, shown below.
  - `forward(self, taskInfo, env)` is the tuner. The harness calls it once per tuning task; it runs until the
    harness refuses a charge (BudgetExhausted). Its final `env.submit` is what gets scored, on a hidden evaluation.
  - `improve(agent_source, problem_statement, ctx)` rewrites the module's own source: it writes the next version.
  - Prompts are module-level constants or inside the functions.
- **Harness API for forward**: `env.task()`; `env.verify(config, tier, scenarios=None, fidelity_s=..., edits=None)`
  returns a result with `score` (0..1), `passed`, `status`, `gates_failed`, `slos_failed`, `summary`, `output`,
  `usd_charged`, `budget`; `env.submit(config, tier, edits=None)`; `env.budget()`. Invalid candidates raise
  GateViolation (free). Design tasks also take the candidate artifact named by the card's `candidate.kind`:
  `bundle_sql=<SQL>` (sql_bundle) or `policy_py=<Python source>` (scheduling_policy), on both verify and submit.
- **LLM building blocks**: `LLMAgentBase(output_fields, name, role=...)(inputs, instruction, iteration)` returns
  one Info per output field; helpers `to_dict`, `to_list`, `score`, `slo_ok`, `brief`; `json`.
- **improve's ctx**: `ctx.chat(messages, purpose)` -> str, `ctx.extract_code(text)`, `ctx.validate(source)` ->
  problems, `ctx.evaluate(source)` (paid run of `forward` on the train tasks), `ctx.budget()`.
- **Additional details**:
  - Every LLM token and every verification second is charged to the same dollar budget, so the score depends on
    how the agent splits money between thinking (LLM calls) and measuring (verification runs).
  - Improvements must be general across PostgreSQL tuning tasks, not settings for one task.
  - Do not write loops that can spin without a charge (e.g. retrying a GateViolation forever with the same input).
\n\n"""

diagnose_system_message = """Here is the implementation of the self-improving tuning agent.

# Agent Implementation
----- Agent Implementation Start -----
{code}
----- Agent Implementation End -----

Your task is to identify ONE detailed plan that would improve the agent's ability to tune PostgreSQL services
cost-efficiently (or its ability to improve itself). The improvement should not be specific to any particular task.
"""

task_issue_prompt = "Here is the log for the agent tuning a task, and the hidden evaluation of what it submitted."

json_instructions = """
Respond precisely in the following format including the JSON start and end markers:

```json
<JSON>
```

In <JSON>, provide a JSON response with the following fields:
{fields}
Your response will be automatically parsed, so ensure that the string response is precisely in the correct format. Do NOT include the `<JSON>` tag in your output."""

_common_fields = """- "potential_improvements": Identify potential improvements to the agent: its tuning strategy, how it splits budget between thinking and measuring, how it uses verification feedback, its prompts, its robustness, or how it improves itself. Focus on general abilities, not settings for this task.
- "improvement_proposal": Choose ONE high-impact improvement from the identified potential improvements and describe it in detail.
- "implementation_suggestion": Referring to the agent summary and implementation, describe what to change in the module to implement the proposal.
- "problem_description": Phrase the improvement proposal and implementation suggestion as a GitHub issue description that an engineer viewing the module can implement.
"""

diagnose_prompt = """
# Task Card
The task the agent was tuning (as the agent saw it).
----- Task Card Start -----
{task_card}
----- Task Card End -----

# Agent Running Log
----- Agent Running Log Start -----
{md_log}
----- Agent Running Log End -----

# Verification History
What the agent measured and the feedback it got.
----- Verification History Start -----
{verify_log}
----- Verification History End -----

# Submissions and Hidden Evaluation
Hidden evaluation of each submission (longer runs on sealed seeds; never shown to the agent during the run).
The last submission is the agent's score on this task (0..1).
----- Hidden Evaluation Start -----
{hidden_log}
----- Hidden Evaluation End -----

# Spend
{spend}
""" + json_instructions.format(fields="""- "log_summarization": Analyze the above logs and summarize how the agent tried to tune the task: what it proposed, how it measured, what feedback it used, how it spent the budget, and any issues encountered.
""" + _common_fields)

diagnose_prompt_nosubmission = """The agent sometimes ends a tuning run without submitting any candidate, or submits nothing better than the default, which scores like an empty patch. Handle cases where the agent fails to submit, for example by submitting a safe candidate early and only replacing it with measured improvements.
""" + json_instructions.format(fields=_common_fields)

diagnose_prompt_noise = """Verification results are noisy: short runs on random seeds can rank candidates differently from the long hidden evaluation. Take the measurement noise into account, for example by re-measuring promising candidates at higher fidelity before submitting, or by spending less on many cheap noisy runs.
""" + json_instructions.format(fields=_common_fields)

problem_description_prompt = """# To Implement\n\n{implementation_suggestion}\n\n{problem_description}"""


def get_problem_description_prompt(response_json: dict) -> str:
    return agent_summary + problem_description_prompt.format(
        implementation_suggestion=response_json["implementation_suggestion"],
        problem_description=response_json["problem_description"])
