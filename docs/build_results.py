#!/usr/bin/env python3
"""Rebuild docs/results.json from harness run directories.

Usage:  python3 docs/build_results.py <runs_root> [--keep-sample]

Walks <runs_root> for summary.json files written by harness/summary.py and turns each
calibrated task run into one row of "runs". The "tasks", "loops" and "rsi" sections of the
existing results.json are kept as they are, so edit those by hand. Runs from the meta phase
(candidate evaluations inside an improver run) and uncalibrated runs are skipped.
"""
import datetime
import json
import sys
from pathlib import Path

HERE = Path(__file__).parent


def row(s: dict) -> dict | None:
    l3 = s.get("layer3") or {}
    if s.get("phase") == "meta" or s.get("kind") == "improver" or not l3.get("calibrated"):
        return None
    l2 = s.get("layer2") or {}
    b = l2.get("buckets_usd") or {}
    return {
        "loop": s.get("loop"), "task": s.get("task_id"), "regime": s.get("regime"), "seed": s.get("seed", 0),
        "budget_usd": s.get("budget_usd"),
        "anytime_A": l3.get("anytime_A"),
        "cost_to_target": l3.get("cost_to_target") or {},
        "q_curve": [list(p) for p in l3.get("q_curve") or []],
        "final_q": (s.get("final") or {}).get("q"),
        "buckets_usd": {k: b.get(k, 0.0) for k in ("think", "read", "verify")},
        "total_usd": l2.get("total_usd"),
        "payback_hours": s.get("payback_hours"),  # not computed by the harness yet
    }


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        print(__doc__)
        return 2
    out_path = HERE / "results.json"
    data = json.loads(out_path.read_text())
    rows, skipped = [], 0
    for f in sorted(Path(args[0]).rglob("summary.json")):
        r = row(json.loads(f.read_text()))
        if r is None:
            skipped += 1
        else:
            rows.append(r)
    if not rows:
        print(f"no calibrated task runs under {args[0]} ({skipped} skipped); results.json left unchanged")
        return 1
    known = {l["id"] for l in data.get("loops", [])}
    for name in sorted({r["loop"] for r in rows} - known):
        print(f"warning: loop '{name}' is not in the \"loops\" section, so it will not appear on the site")
    data["runs"] = rows
    data["meta"]["updated"] = datetime.date.today().isoformat()
    if "--keep-sample" not in sys.argv:
        data["meta"]["sample"] = False
        data["meta"].pop("sample_note", None)
    out_path.write_text(json.dumps(data, indent=1) + "\n")
    print(f"wrote {len(rows)} runs to {out_path} ({skipped} skipped)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
