# AGENTS.md — Synapse

Guidance for human and AI contributors. `tasks.md` is the master directive
(SYNAPSE Part I–XVI); read `docs/handoff.md` for current state and `docs/roadmap.md`
for Phase numbering. No separate checklist exists. **Do not claim COMPLETE
without evidence; do not claim AGI; report in Russian to the owner.**

## Build & verify
```powershell
.\.venv\Scripts\python.exe -m pytest -q -m unit      # currently 754 passed, 1 skipped
.\.venv\Scripts\python.exe -m pytest -q -m api       # currently 38 passed
.\.venv\Scripts\python.exe -m black --check <changed files>
.\.venv\Scripts\python.exe -m flake8 --max-line-length=100 --select=F <changed files>
```
Do not weaken/remove tests to go green. No `git push` without authorization.

## Model & training
`Qwen/Qwen3-1.7B` `70d244cc…`, SHA256 `693978c7…0169b`, `tie_word_embeddings`;
do not change base/revision or active adapters without authorization. Real
training = `synapse.training.train_lora` (LoRA); `init_adapter_path` continues
from a parent (fail-closed, parent never modified); `seed`/`max_grad_norm`/
`learning_rate` optional; **not proven** retention; honest negative results.

## Statistics (no scipy)
`synapse.learning.p117_stats`, `synapse.learning.retention_stats`: `mcnemar_exact`,
`mcnemar_exact_power*`, `wilson`, paired bootstrap, `apply_holm_to_multiseed`,
`apply_global_holm`, `retention_power_report`, `sigma_diff_from_rows`; no pooled
claim; pre-registered α/min-effect/n; don't tune on holdout; multiplicity.

## Scope
Prefer small slices; don't expand before central proof (§58); no new deps; no
committed secrets/artifacts; no COMPLETE without proof; EXPERIMENTAL honest.
