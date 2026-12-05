"""Ablation figure: small multiples, one row per mechanism, one column per metric; x = arm, one series per task.

Static PNG/SVG for slides (no hover layer). Identity is never color-alone: each task has its own marker and a
legend; the numbers are in ablation.md (table view). Palette: reference categorical slots 1-3 (validated all-pairs,
light); text stays in text inks.
"""
from __future__ import annotations

import json
from pathlib import Path

MODES = ("current", "plus", "heavy")
ARM_LABEL = {"current": "current", "plus": "a little\nmore costly", "heavy": "very\ncostly"}
SERIES = ["#257de0", "#f47230", "#00b894"]   # slots 1-3 (blue, orange, aqua)
MARKERS = ["o", "s", "^"]
TEXT, TEXT2, GRID = "#191919", "#666666", "#e6e6e6"

PANELS = {
    "verify": [("A_score", "Anytime quality A\n(hidden score, log-$ area)"),
               ("score_final", "Final hidden score"),
               ("n_verify", "Candidates measured\nper run"),
               ("n_trials", "Verification trials\nper run")],
    "meta": [("A_meta", "Anytime best fitness\n(over meta $)"),
             ("gain", "Best fitness gain\nover initial agent"),
             ("meta_spent_usd", "Meta $ spent\n(metered)"),
             ("n_children", "Self-modified children\nevaluated")],
}
ROW_TITLE = {"verify": "Verification mechanism (one tuning run, fixed $ budget)",
             "meta": "Meta-improvement mechanism (DGM, fixed meta budget)"}


def plot(out_dir: Path) -> str:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    res = json.loads((Path(out_dir) / "ablation.json").read_text())
    s = res["summary"]
    tasks = sorted({t for kind in s.values() for t in kind})
    plt.rcParams.update({"font.size": 9, "axes.edgecolor": GRID, "axes.labelcolor": TEXT2, "xtick.color": TEXT2,
                         "ytick.color": TEXT2, "text.color": TEXT, "axes.titlesize": 9, "axes.titleweight": "bold"})
    fig = plt.figure(figsize=(13, 7), layout="constrained")
    rows = fig.subfigures(2, 1, hspace=0.06)
    axes = []
    for r, kind in enumerate(("verify", "meta")):
        rows[r].suptitle(ROW_TITLE[kind], x=0.01, ha="left", fontsize=10.5, fontweight="bold", color=TEXT)
        axes.append(rows[r].subplots(1, 4))
    for r, kind in enumerate(("verify", "meta")):
        for c, (key, title) in enumerate(PANELS[kind]):
            ax = axes[r][c]
            ax.set_title(title, loc="left", color=TEXT)
            ax.grid(axis="y", color=GRID, linewidth=0.8)
            ax.set_axisbelow(True)
            for side in ("top", "right"):
                ax.spines[side].set_visible(False)
            for i, task in enumerate(tasks):
                modes = (s.get(kind) or {}).get(task) or {}
                xs, ms, sds = [], [], []
                for j, m in enumerate(MODES):
                    x = (modes.get(m) or {}).get(key)
                    if not x:
                        continue
                    off = (i - (len(tasks) - 1) / 2) * 0.12
                    xs.append(j + off), ms.append(x["mean"]), sds.append(x["sd"])
                    ax.scatter([j + off] * len(x["values"]), x["values"], s=10, color=SERIES[i % 3],
                               alpha=0.35, linewidths=0, zorder=2)
                if not xs:
                    continue
                ax.plot(xs, ms, color=SERIES[i % 3], linewidth=2, zorder=3)
                ax.errorbar(xs, ms, yerr=sds, fmt=MARKERS[i % 3], color=SERIES[i % 3], markersize=7,
                            markeredgecolor="white", markeredgewidth=1.5, elinewidth=1.5, capsize=0, zorder=4,
                            label=task if (r, c) == (0, 0) else None)
            ax.set_xticks(range(len(MODES)), [ARM_LABEL[m] for m in MODES])
            ax.set_xlim(-0.5, len(MODES) - 0.5)
    handles, labels = axes[0][0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="outside upper right", ncols=len(tasks), frameon=False)
    grid = json.loads((Path(out_dir) / "grid.json").read_text()) if (Path(out_dir) / "grid.json").exists() else {}
    dry = grid.get("fake_llm") or str(grid.get("bench", "")).startswith("fake")
    fig.suptitle(("DRY RUN (scripted LLM / fake bench): pipeline check, NOT results.  " if dry else "") +
                 "Does the benchmark detect a costlier mechanism in the RSI loop?  (mean ± sd over seeds; "
                 "faint dots = seeds)", x=0.01, ha="left", fontsize=11.5, color=TEXT,
                 fontweight="bold" if dry else "normal")
    png, svg = Path(out_dir) / "ablation.png", Path(out_dir) / "ablation.svg"
    fig.savefig(png, dpi=180)
    fig.savefig(svg)
    plt.close(fig)
    return str(png)
