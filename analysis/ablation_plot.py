"""Ablation figure + table for local DGM runs: does the benchmark detect a costlier verify / meta mechanism?

Layout (runs roots):  current arm = <baseline root per task>;  other arms = <abl_root>/<TASK>/<dim>_<arm>
Per run: best-so-far hidden score (DGM fitness) vs cumulative meta $ at the end of each generation (q(C) curve).

  python -m analysis.ablation_plot --abl-root runs/abl --out results/ablation.png --md results/ablation.md \
      PGD-FANOUT-01=runs/fanout_qwen PGD-TENANT-01=runs/tenant_qwen PG-01=runs/pg01_qwen
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from analysis.dgm_results import _jsonl, _read_json, find_dgm_dir

ARMS = ["current", "plus", "heavy"]
DIMS = {"verify": "Verification mechanism (--verify-mode)", "meta": "Meta-improvement mechanism (--meta-mode)"}
# Ordinal one-hue ramp (validated: dataviz validate_palette --ordinal, light surface): light = cheapest arm.
ARM_COLOR = {"current": "#84b9f3", "plus": "#257de0", "heavy": "#0f4a96"}
ARM_LABEL = {"verify": {"current": "current (1 trial)", "plus": "plus (+confirm improvements)",
                        "heavy": "heavy (3 trials, median)"},
             "meta": {"current": "current (1 eval/child)", "plus": "plus (+confirm improving child)",
                      "heavy": "heavy (3 evals/child)"}}
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"


def curve(root: Path) -> dict | None:
    """{x: cumulative meta $ per generation, y: best-so-far fitness, ...} or None if no run yet."""
    d = find_dgm_dir(root) if root.exists() else None
    if d is None:
        return None
    agents = [m for m in (_read_json(p) for p in (d / "agents").glob("*/metadata.json")) if m]
    init = next((m for m in agents if m["agent_id"] == "initial"), None)
    if not init or init.get("fitness") is None:
        return None
    x0 = 0.0
    for t in init.get("per_task") or []:
        s = _read_json(d / "agents" / "initial" / "eval" / t["task_id"] / "summary.json") or {}
        x0 += (s.get("layer2") or {}).get("total_usd") or 0.0
    xs, ys, best = [x0], [init["fitness"]], init["fitness"]
    for g in _jsonl(d / "dgm_metadata.jsonl"):
        fits = [m["fitness"] for m in agents if m.get("generation") == g["generation"] and m.get("fitness") is not None]
        best = max([best] + fits)
        xs.append(g["meta_spent_usd"])
        ys.append(best)
    summ = _read_json(d / "summary.json")
    evals = [(_read_json(p) or {}).get("layer2", {}) for p in (d / "agents").rglob("eval*/*/summary.json")]
    v = sum((e.get("buckets_usd") or {}).get("verify", 0.0) for e in evals)
    tot = sum(e.get("total_usd", 0.0) for e in evals)
    return {"x": xs, "y": ys, "done": summ is not None, "meta_spent": summ["meta_spent_usd"] if summ else xs[-1],
            "gens": len(xs) - 1, "best": best, "verify_share": v / tot if tot else None,
            "children": sum(1 for m in agents if m["agent_id"] != "initial"),
            "compiled": sum(1 for m in agents if m["agent_id"] != "initial" and m.get("compiled"))}


def collect(tasks: dict[str, Path], abl_root: Path) -> dict:
    data = {}
    for dim in DIMS:
        for task, base in tasks.items():
            for arm in ARMS:
                root = base if arm == "current" else abl_root / task / f"{dim}_{arm}"
                data[(dim, task, arm)] = curve(root)
    return data


def plot(data: dict, tasks: list[str], out: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(len(DIMS), len(tasks), figsize=(4.2 * len(tasks), 3.6 * len(DIMS)), squeeze=False,
                             sharey=True)
    for i, dim in enumerate(DIMS):
        for j, task in enumerate(tasks):
            ax = axes[i][j]
            for arm in ARMS:
                c = data.get((dim, task, arm))
                if not c:
                    continue
                ax.step(c["x"], c["y"], where="post", color=ARM_COLOR[arm], lw=2, label=ARM_LABEL[dim][arm])
                ax.plot(c["x"], c["y"], "o", ms=8, color=ARM_COLOR[arm], mec="white", mew=2)
                ax.annotate(f"{c['y'][-1]:.2f}{'' if c['done'] else ' (running)'}", (c["x"][-1], c["y"][-1]),
                            xytext=(6, 0), textcoords="offset points", va="center", fontsize=8, color=TEXT)
            ax.set_title(task, fontsize=10, color=TEXT, loc="left")
            ax.set_ylim(-0.03, 1.05)
            xmax = max([3.0] + [max(c["x"]) for a in ARMS if (c := data.get((dim, task, a)))])
            ax.set_xlim(0, xmax * 1.12)  # same $ range in every panel (meta budget $3) + room for end labels
            ax.grid(True, color=GRID, lw=0.8)
            ax.set_axisbelow(True)
            for s in ("top", "right"):
                ax.spines[s].set_visible(False)
            for s in ("left", "bottom"):
                ax.spines[s].set_color("#bbbbbb")
            ax.tick_params(colors=TEXT2, labelsize=8)
            if j == 0:
                ax.set_ylabel(f"{DIMS[dim].split(' (')[0]}\nbest hidden score so far", fontsize=9, color=TEXT)
            if i == len(DIMS) - 1:
                ax.set_xlabel("cumulative meta spend ($)", fontsize=9, color=TEXT)
        handles, labels = axes[i][0].get_legend_handles_labels()
        for ax in axes[i]:
            h, lab = ax.get_legend_handles_labels()
            if len(h) > len(handles):
                handles, labels = h, lab
        if handles:
            axes[i][-1].legend(handles, labels, fontsize=8, frameon=False, loc="lower right",
                               title=DIMS[dim], title_fontsize=8)
    fig.suptitle("DGM on local Docker (qwen4-35b-a3b): best hidden score vs meta spend, per ablation arm",
                 fontsize=11, color=TEXT, x=0.01, ha="left")
    fig.tight_layout()
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=150, facecolor="white")


def table(data: dict, tasks: list[str]) -> str:
    rows = ["| ablation | task | arm | best hidden score | gens done | meta $ spent | children (compiled) | "
            "verify share of eval $ | state |", "|---|---|---|---|---|---|---|---|---|"]
    for dim in DIMS:
        for task in tasks:
            for arm in ARMS:
                c = data.get((dim, task, arm))
                if not c:
                    rows.append(f"| {dim} | {task} | {arm} | – | – | – | – | – | not run |")
                    continue
                vs = "–" if c["verify_share"] is None else f"{100 * c['verify_share']:.0f}%"
                rows.append(f"| {dim} | {task} | {arm} | {c['best']:.3f} | {c['gens']} | {c['meta_spent']:.3f} | "
                            f"{c['children']} ({c['compiled']}) | {vs} | {'done' if c['done'] else 'running'} |")
    return "\n".join(rows) + "\n"


def main(argv=None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--abl-root", default="runs/abl")
    ap.add_argument("--out", default="results/ablation.png")
    ap.add_argument("--md", default=None)
    ap.add_argument("runs", nargs="+", help="TASK_ID=baseline runs root (the 'current' arm)")
    a = ap.parse_args(argv)
    tasks = dict((s.split("=", 1)[0], Path(s.split("=", 1)[1])) for s in a.runs)
    data = collect(tasks, Path(a.abl_root))
    plot(data, list(tasks), Path(a.out))
    t = table(data, list(tasks))
    if a.md:
        Path(a.md).write_text(t)
    print(t)
    print(json.dumps({"figure": a.out}))


if __name__ == "__main__":
    main()
