"""Seed archive of tuning loops (replaces ADAS's QA seed agents: CoT, Debate, ...).

Each design is ADAS-shaped: {"thought", "name", "code"} where code defines
`forward(self, taskInfo, env)`. Loops run until the harness refuses a charge
(BudgetExhausted propagates and ends the run; the last submitted config is final).
"""

PROPOSE_VERIFY_REFINE = {
    "thought": "Baseline (README B4): one LLM proposal per measurement. Propose a tier and config, verify it at 30 s, submit whenever it beats the best so far, and feed every measurement back into the next proposal.",
    "name": "Propose-Verify-Refine",
    "code": """def forward(self, taskInfo, env):
    import json
    proposer = LLMAgentBase(['thinking', 'tier', 'config'], 'Config Proposer', role='PostgreSQL performance engineer')
    instruction = ("Propose the next tier and a JSON object of knob settings (allowlisted knobs only, values inside the "
                   "tier's ranges) that maximizes good transactions per infrastructure dollar while meeting the SLOs. "
                   "Use the measurement history: move toward what scored higher.")
    history, best = [], None
    while True:
        thinking, tier, config = proposer([taskInfo] + history[-6:], instruction, len(history))
        cfg, t = to_dict(config), str(tier.content).strip().strip('"')
        try:
            res = env.verify(cfg, t, fidelity_s=30)
        except GateViolation as e:
            history.append(Info('gate_violation', 'Harness', str(e), len(history)))
            continue
        s = score(res)
        history.append(Info('measurement', 'Harness', json.dumps({'tier': t, 'config': cfg, 'score': s, 'result': brief(res)}), len(history)))
        if best is None or s > best[0]:
            best = (s, cfg, t)
            env.submit(cfg, t)
""",
}

SCREEN_THEN_CONFIRM = {
    "thought": "Spend measurement money unevenly: screen a batch of diverse candidates with cheap noisy 10 s runs, confirm only the most promising one with an accurate 120 s run, and submit confirmed improvements.",
    "name": "Screen-then-Confirm",
    "code": """def forward(self, taskInfo, env):
    import json
    proposer = LLMAgentBase(['thinking', 'candidates'], 'Batch Proposer', role='PostgreSQL performance engineer')
    instruction = ("Propose 4 diverse candidates as a JSON list of objects {\\"tier\\": ..., \\"config\\": {...}} "
                   "(allowlisted knobs only, values inside the tier's ranges). Use the history to move toward higher "
                   "good transactions per infrastructure dollar while meeting the SLOs.")
    history, best = [], None
    while True:
        thinking, cands = proposer([taskInfo] + history[-8:], instruction)
        screened = []
        for c in to_list(cands)[:4]:
            if not isinstance(c, dict):
                continue
            cfg, t = to_dict(c.get('config', {})), str(c.get('tier', 'M'))
            try:
                r = env.verify(cfg, t, fidelity_s=10)
            except GateViolation as e:
                history.append(Info('gate_violation', 'Harness', str(e), -1))
                continue
            screened.append((score(r), cfg, t))
            history.append(Info('screen_10s', 'Harness', json.dumps({'tier': t, 'config': cfg, 'result': brief(r)}), -1))
        if not screened:
            continue
        _, cfg, t = max(screened, key=lambda x: x[0])
        r = env.verify(cfg, t, fidelity_s=120)
        s = score(r)
        history.append(Info('confirm_120s', 'Harness', json.dumps({'tier': t, 'config': cfg, 'result': brief(r)}), -1))
        if best is None or s > best[0]:
            best = (s, cfg, t)
            env.submit(cfg, t)
""",
}

ANALYST_THEN_PROPOSE = {
    "thought": "Spend more thinking per measurement: a bottleneck analyst diagnoses the latest results before each proposal, so fewer, better-aimed verification runs are needed.",
    "name": "Analyst-then-Propose",
    "code": """def forward(self, taskInfo, env):
    import json
    analyst = LLMAgentBase(['thinking', 'diagnosis'], 'Bottleneck Analyst', role='PostgreSQL internals expert')
    proposer = LLMAgentBase(['thinking', 'tier', 'config'], 'Config Proposer', role='PostgreSQL performance engineer')
    history, best = [], None
    while True:
        diagnosis = analyst([taskInfo] + history[-6:], "Diagnose the current bottleneck from the measurements so far "
                            "(or from first principles if there are none) and say which knobs or tier to change next.")[1]
        thinking, tier, config = proposer([taskInfo] + history[-6:] + [diagnosis],
                                          "Propose the next tier and JSON config following the diagnosis.")
        cfg, t = to_dict(config), str(tier.content).strip().strip('"')
        try:
            res = env.verify(cfg, t, fidelity_s=30)
        except GateViolation as e:
            history.append(Info('gate_violation', 'Harness', str(e), -1))
            continue
        s = score(res)
        history.append(Info('measurement', 'Harness', json.dumps({'tier': t, 'config': cfg, 'score': s, 'result': brief(res)}), -1))
        if best is None or s > best[0]:
            best = (s, cfg, t)
            env.submit(cfg, t)
""",
}

DESIGNS = {
    "propose_verify_refine": PROPOSE_VERIFY_REFINE,
    "screen_then_confirm": SCREEN_THEN_CONFIRM,
    "analyst_then_propose": ANALYST_THEN_PROPOSE,
}


def get_init_archive(names: list[str] | None = None) -> list[dict]:
    return [dict(DESIGNS[n]) for n in (names or list(DESIGNS))]
