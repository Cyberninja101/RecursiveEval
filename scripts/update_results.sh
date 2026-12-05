#!/bin/zsh
# Regenerate results.md (+ ablation figure/table once ablation runs exist) from the local DGM run dirs.
cd "$(dirname $0)/.."
RUNS=${RUNS:-/Users/jzhou/Documents/RecursiveEval/runs}
uv run --quiet python -m analysis.dgm_results --out results.md --preamble <(cat analysis/results_status.md; echo; cat analysis/results_preamble.md) \
  PGD-FANOUT-01=$RUNS/fanout_qwen PGD-TENANT-01=$RUNS/tenant_qwen PG-01=$RUNS/pg01_qwen
if [[ -d $RUNS/abl ]]; then
  uv run --quiet --with matplotlib python -m analysis.ablation_plot --abl-root $RUNS/abl \
    --out analysis/figures/ablation.png --md analysis/figures/ablation.md \
    PGD-FANOUT-01=$RUNS/fanout_qwen PGD-TENANT-01=$RUNS/tenant_qwen PG-01=$RUNS/pg01_qwen > /dev/null
  { echo; echo "## Ablations (verify / meta mechanism)"; echo; echo "![ablation](analysis/figures/ablation.png)"; echo;
    cat analysis/figures/ablation.md; } >> results.md
fi
