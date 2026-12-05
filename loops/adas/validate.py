"""Static check of candidate loop code. AST only: nothing is executed. Used by the harness
(authoritative, before launching paid runs) and by the improver (to fix code before paying)."""
from __future__ import annotations

import ast

SIGNATURE = ["self", "taskInfo", "env"]


def validate_forward_code(code: str) -> list[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"syntax error: {e}"]
    body = [n for n in tree.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
    if len(body) != 1 or not isinstance(body[0], ast.FunctionDef):
        return ["code must contain exactly one top-level function `def forward(self, taskInfo, env):` "
                "(put imports inside the function)"]
    f = body[0]
    problems = []
    if f.name != "forward":
        problems.append(f"function must be named forward, got {f.name}")
    args = [a.arg for a in f.args.args]
    if args != SIGNATURE or f.args.vararg or f.args.kwarg or f.args.kwonlyargs:
        problems.append(f"signature must be forward(self, taskInfo, env), got ({', '.join(args)})")
    return problems
