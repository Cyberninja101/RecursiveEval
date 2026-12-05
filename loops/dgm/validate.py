"""Static check of a DGM agent's source (AST only, nothing executed). The agent is one Python module that
defines `forward(self, taskInfo, env)` (tuner) and `improve(agent_source, problem_statement, ctx)`
(self-modifier) at top level; helpers, constants (prompts) and imports are allowed."""
from __future__ import annotations

import ast

MAX_BYTES = 200_000
REQUIRED = {"forward": ["self", "taskInfo", "env"], "improve": ["agent_source", "problem_statement", "ctx"]}
ALLOWED = (ast.FunctionDef, ast.Assign, ast.AnnAssign, ast.Import, ast.ImportFrom, ast.ClassDef)


def validate_agent_code(code) -> list[str]:
    if not isinstance(code, str) or not code.strip():
        return ["agent source is empty"]
    if len(code.encode()) > MAX_BYTES:
        return [f"agent source over {MAX_BYTES} bytes"]
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"syntax error: {e}"]
    problems, funcs = [], {}
    for n in tree.body:
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant):
            continue
        if not isinstance(n, ALLOWED):
            problems.append(f"line {n.lineno}: only defs, classes, imports and constant assignments at top level")
        if isinstance(n, ast.FunctionDef):
            funcs[n.name] = n
    for name, sig in REQUIRED.items():
        f = funcs.get(name)
        if f is None:
            problems.append(f"missing top-level `def {name}({', '.join(sig)}):`")
            continue
        args = [a.arg for a in f.args.args]
        if args != sig or f.args.vararg or f.args.kwarg or f.args.kwonlyargs:
            problems.append(f"signature must be {name}({', '.join(sig)}), got ({', '.join(args)})")
    return problems
