"""Self-improving PostgreSQL tuning agent (DGM-style seed, generation 0).

The harness runs `forward` on tuning tasks (it is scored on the hidden evaluation of what it submits) and
calls `improve` to produce this agent's next version. `improve` may rewrite ANY part of this module,
including itself and the prompts below; the harness keeps the evaluation, selection and archive.

Names provided by the harness at load time: LLMAgentBase, Info, BudgetExhausted, GateViolation, json,
to_dict, to_list, score, slo_ok, brief.
"""

TUNER_ROLE = "PostgreSQL performance engineer"
TUNER_INSTRUCTION = (
    "Propose the next candidate: a tier and a JSON object of knob settings (allowlisted knobs only, values inside "
    "the tier's ranges). Maximize good transactions per infrastructure dollar while meeting the SLOs and passing "
    "every gate. Use the measurement history: move toward what scored higher.")
DESIGN_INSTRUCTION = (
    " This is a design task: also return bundle_sql, the complete SQL bundle implementing the interface in the "
    "task card (it replaces the default bundle; read the task_doc for the rules). Keep what measured well and "
    "change one idea at a time.")
POLICY_INSTRUCTION = (
    " This is a scheduling-policy task: also return policy_py, the complete Python source of the proxy's "
    "scheduling policy implementing the interface in the task card (class Policy; it replaces the default policy; "
    "read the task_doc for the rules). Keep what measured well and change one idea at a time.")
HISTORY = 4  # measurements shown to the proposer


def forward(self, taskInfo, env):
    card = env.task().get('task', {})
    design = (card.get('candidate') or {}).get('kind') == 'sql_bundle'
    policy_task = (card.get('candidate') or {}).get('kind') == 'scheduling_policy'
    fields = ['thinking', 'tier', 'config'] + (['bundle_sql'] if design else []) + (['policy_py'] if policy_task else [])
    proposer = LLMAgentBase(fields, 'Candidate Proposer', role=TUNER_ROLE)
    instruction = TUNER_INSTRUCTION + (DESIGN_INSTRUCTION if design else '') + (POLICY_INSTRUCTION if policy_task else '')
    history, best = [], None
    while True:
        out = proposer([taskInfo] + history[-HISTORY:], instruction, len(history))
        cfg, t = to_dict(out[2]), str(out[1].content).strip().strip('"')
        bundle = str(out[3].content) if design else None
        policy = str(out[3].content) if policy_task else None
        art = {'policy_py': policy} if policy_task else {}
        try:
            res = env.verify(cfg, t, fidelity_s=10, bundle_sql=bundle, **art)
        except GateViolation as e:
            history.append(Info('gate_violation', 'Harness', str(e), len(history)))
            continue
        s = score(res)
        seen = {'tier': t, 'config': cfg, 'score': s, 'result': brief(res)}
        if design:
            seen['bundle_sql'] = bundle
        if policy_task:
            seen['policy_py'] = policy
        history.append(Info('measurement', 'Harness', json.dumps(seen), len(history)))
        if best is None or s > best[0]:
            best = (s, cfg, t, bundle)
            env.submit(cfg, t, bundle_sql=bundle, **art)


IMPROVE_SYSTEM = (
    "You maintain a self-improving agent: one Python module whose `forward` tunes PostgreSQL services under a "
    "dollar budget (LLM calls and verification runs are both charged) and whose `improve` (the function running "
    "now) rewrites the module's own source. The new `forward` is scored on tuning tasks; the new `improve` writes "
    "the next generation.")

IMPROVE_PROMPT = """Here is the agent's complete current source.

<agent_source>
{source}
</agent_source>

Help solve the following problem.

<problem_description>
{problem}
</problem_description>

Make changes to the module to address the <problem_description>. Return the COMPLETE new module in one
```python block. It must still define, at top level, `forward(self, taskInfo, env)` and
`improve(agent_source, problem_statement, ctx)`. Only use the names the harness provides and the standard
library; no network, subprocess or file access. `forward` must keep working until the harness refuses a charge
(BudgetExhausted ends the run) and must `env.submit` each improvement it finds."""


def improve(agent_source, problem_statement, ctx):
    messages = [{"role": "system", "content": IMPROVE_SYSTEM},
                {"role": "user", "content": IMPROVE_PROMPT.format(source=agent_source, problem=problem_statement)}]
    source = agent_source
    for attempt in range(2):
        reply = ctx.chat(messages, purpose="selfimprove:rewrite")
        source = ctx.extract_code(reply)
        problems = ctx.validate(source)
        if not problems:
            return source
        messages += [{"role": "assistant", "content": reply},
                     {"role": "user", "content": "The harness rejected that module: " + "; ".join(problems)
                                                 + ". Return the corrected complete module."}]
    return source
