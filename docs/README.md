# Project site

Static page served by GitHub Pages from this folder. No build step.

- `index.html`: the arcade-themed results page (markup, styles, script).
- `demo.js`, `demo.css`, `demo.json`: the interactive trial comparison at the top of the page and its recorded inputs.
- `results.json`: every number and status line the results page shows.
- `overview.html`: the plain overview page, linked from the footer of `index.html`.

## Preview locally

```
cd docs && python3 -m http.server 8000
```

Then open http://localhost:8000. Opening `index.html` directly does not work, because the
browser blocks the page from loading `results.json`.

## Update the results

Regenerate the interactive comparison from the checked-in trial JSON after installing the CLI from the repository root.

```bash
allocbench export-demo --output docs/demo.json
```

The demo replays public development measurements. The CLI command shown under each comparison runs a fresh Docker trial locally.

Edit `results.json` by hand. Everything in it must be measured: do not add placeholder numbers.

- `meta.status`: text of the yellow banner at the top. Delete the field to hide the banner.
- `meta.next`, `meta.setup`: the lists in the last section.
- `dgm`: one entry per task run, with one row per agent (seed and children). Set
  `"partial": true` on a score from a run that is still in progress, and `self_reported` on an
  agent whose own dev measurement differs from its hidden score.
- `seed_spend`: the spend bars. The first entry also drives the THINK vs MEASURE bars in the hero.
- `tenant_gate`: the gate calibration table.
- `tasks`: the task cards and their status.

## Publish

In the repo go to Settings, Pages, "Deploy from a branch", and choose `main` and `/docs`.
