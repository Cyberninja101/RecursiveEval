#!/bin/zsh
# One DGM (RSI) run on local Docker with qwen4-35b-a3b via Vercel AI Gateway, same settings as runs/fanout_qwen.
#   scripts/run_dgm_local.sh <TASK_ID> <RUNS_ROOT> [extra dgm flags, e.g. --verify-mode heavy | --meta-mode plus]
# Calibrates first unless <RUNS_ROOT>/_calibration/<TASK_ID>.json exists (or a parent dir has one).
# Trials from parallel runs are serialized by local_runner's host-wide flock, so measurements never share CPUs.
set -e
TASK=$1; R=$2; shift 2
cd "$(dirname $0)/.."
export ALLOCBENCH_UPSTREAM_RPM=${ALLOCBENCH_UPSTREAM_RPM:-5}  # Vercel: qwen4-35b-a3b is capped at 5 req/min per account
mkdir -p $R
if [[ ! -f $R/_calibration/$TASK.json && ! -f $R/../_calibration/$TASK.json ]]; then
  echo "calibrate $TASK start $(date)" >> $R/pipeline.log
  uv run --quiet python -m harness.cli calibrate --task $TASK --bench local-docker --smoke --runs $R > $R/calibrate.log 2>&1
fi
echo "dgm $TASK start $(date) flags: $*" >> $R/pipeline.log
uv run --quiet python -m harness.cli dgm --bench local-docker --launcher docker --smoke --runs $R \
  --model alibaba/qwen4-35b-a3b --max-tokens 12000 --reasoning-max-tokens 2000 \
  --train $TASK --meta-budget 3.0 --generations 2 --selfimprove-size 1 \
  --child-budget 0.5 --step-budget 0.5 --run-timeout-s 14400 "$@" > $R/dgm.log 2>&1 || rc=$?
echo "dgm $TASK done $(date) exit=${rc:-0}" >> $R/pipeline.log
