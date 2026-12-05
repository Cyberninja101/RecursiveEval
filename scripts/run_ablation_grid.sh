#!/bin/zsh
# Local ablation grid: {verify, meta} x {plus, heavy} x 3 tasks; the 'current' arm is each task's baseline run.
# At most $PAR DGM processes at once; trials are serialized host-wide by local_runner's flock (clean measurements).
# Order: verify ablation first, then meta. Each arm reuses its task's baseline calibration (copied).
cd "$(dirname $0)/.."
RUNS=${RUNS:-/Users/jzhou/Documents/RecursiveEval/runs}
PAR=${PAR:-4}
typeset -A BASE=(PGD-FANOUT-01 fanout_qwen PGD-TENANT-01 tenant_qwen PG-01 pg01_qwen)
jobs_list=()
for dim in verify meta; do
  for arm in plus heavy; do
    for task in PGD-FANOUT-01 PGD-TENANT-01 PG-01; do
      jobs_list+=("$dim $arm $task")
    done
  done
done
for j in "${jobs_list[@]}"; do
  set -- ${=j}; dim=$1; arm=$2; task=$3
  R=$RUNS/abl/$task/${dim}_$arm
  if [[ -f $R/dgm.log ]]; then continue; fi  # already launched (resume-safe)
  mkdir -p $RUNS/abl/$task/_calibration
  cp -n $RUNS/${BASE[$task]}/_calibration/$task.json $RUNS/abl/$task/_calibration/ 2>/dev/null
  while (( $(jobs -r | wc -l) >= PAR )); do sleep 15; done
  echo "launch $dim=$arm $task $(date)" >> $RUNS/abl/grid.log
  ./scripts/run_dgm_local.sh $task $R --$dim-mode $arm &
  sleep 5
done
wait
echo "grid done $(date)" >> $RUNS/abl/grid.log
