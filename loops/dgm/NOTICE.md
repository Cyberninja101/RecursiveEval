# Attribution

`loops/dgm` and `harness/dgm.py` port the outer self-improvement loop and self-modify step of the
Darwin Gödel Machine (Zhang, Hu, Lu, Lange, Clune, arXiv:2505.22954, https://github.com/jennyzzt/dgm),
Apache-2.0. Ported pieces, with changes:

- `DGM_outer.py::choose_selfimproves` (`score_child_prop`: sigmoid(10*(score-0.5)) x 1/(1+children),
  plus `random`, `score_prop`, `best`) and `update_archive` (`keep_all` / `keep_better` with noise leeway),
  and the per-generation loop -> `harness/dgm.py`. Entries are tuning tasks instead of SWE-bench issues;
  `solve_empty_patches` -> `no_submission`, `solve_stochasticity` -> `measurement_noise`; the context-length
  entry is not ported. Staged evaluation is not ported.
- `self_improve_step.py::diagnose_problem` and `prompts/self_improvement_prompt.py` (diagnosis prompt, JSON
  keys, `get_problem_description_prompt`) -> `loops/dgm/prompts.py` + `loops/dgm/self_improve.py`. The
  diagnosis sees the parent's tuning-run log, its verification results and its hidden train-task score
  (DGM shows the private test patch and results of train issues the same way).
- `coding_agent.py --self_improve` (agent edits its own repo) -> the agent's own `improve()` function
  rewrites its own source (`loops/dgm/seed/agent.py`). The diagnosis prompt, selection, evaluation and
  archive stay in the harness and are never rewritten.

Fixed upstream issues not carried over: missing comma in the `--choose_selfimproves_method` choices,
`unresolved_ids == 0` list-vs-int comparison, broad `except Exception: pass`.
