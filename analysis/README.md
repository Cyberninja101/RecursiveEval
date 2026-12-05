# Analysis: local suites and the leaderboard

```bash
# 1. Run every candidate in a suite through the local Docker runner (skips results that exist)
python3 -m analysis.run_local analysis/suites/dev.json            # --force to rerun, --only TASK_ID
# 2. Build the leaderboard from results/local/** and runs/**/summary.json
python3 -m analysis.leaderboard                                   # -> results/leaderboard.html, .csv
```

- **Suite** (`suites/dev.json`): per task, a base spec, named variants (e.g. the noisy mode),
  seeds and candidates. Each candidate has a role: `default` (anchors q = 0), `reference`
  (anchors q = 1) or `sample`. Add an agent's submission as another candidate with its
  `bundle_path` / `policy_path`, `config` and `tier`.
- **Scoring:** E = good requests per $ of the database tier (Jeff's `PriceSheet.infra_cost`
  formula, prices from `prices/2026-12-05.yaml`). q = clip((E − E_default) / (E_ref − E_default))
  on the same variant and seed. A failed gate sets q = 0.
- **Loop runs:** the leaderboard also lists `runs/<loop>/<task>/<regime>/seed<k>/summary.json`
  from Jeff's orchestrator (anytime A, final q, spend split) once those exist.
- Dev seeds and uncalibrated tasks: treat scores as indicative until calibration (repeats,
  noise band) per the main README.
