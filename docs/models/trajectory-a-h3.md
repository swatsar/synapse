# Trajectory A: Independent Competence Acquisition (H3)

**Status:** Experimental, partially positive, not statistically significant.
**Protocol:** 1.0 · **Date:** 2026-12-02

## Research question and hypothesis

Can a small local model, after an auditable interactive teaching session with a
deterministic exact-Fraction teacher, classify unseen fraction-equality claims
better than the unmodified base model **without teacher assistance**?

H3 — independent competence acquisition on one narrow, formally checkable
task class. H3 is **not** established by this run.

## Design

- Base: `Qwen--Qwen3-1.7B`, tree SHA-256
  `693978c7a65a99a7980f88d058747f5306b8b53c47f41c96477e3e19fa20169b`
  (recomputed after the run and unchanged).
- Teacher: deterministic `Fraction` solver, an allowed teacher type. No hidden
  reasoning traces and no external LLM were used.
- Task: decide whether `a/b OP c/d = claimed` is correct, answered with the
  minimal JSON contract `{"correct": true|false}`.
- Exam: first 20 cases of the frozen P1.17 sealed holdout (seed 20261122).
  Training cases were generated with a separate seeded generator and verified
  disjoint from every sealed expression.
- Training: 8 balanced verified examples (4 correct / 4 incorrect), 2 LoRA
  steps, chat template, class-focused loss (alpha 0.8), isolated candidate
  adapter. No base weights were modified and no adapter was activated.
- Questions were authored by a deterministic template, not the internal model.
  This is recorded explicitly in the session provenance.

## Iterations and negative results

| Run | Defect found | Result |
|---|---|---|
| 1 | Training-text dedup collapsed 8 distinct tasks into 2 answers | +0.15 accuracy, but invalid methodology |
| 2 | Generated train set was imbalanced (2 true / 6 false); model collapsed to one class | 0.00 accuracy delta |
| 3 | Balanced generator (4 / 4) and envelope-preserving training text | +0.15 accuracy |

Runs 1 and 2 are reported rather than hidden. The fixes are covered by unit
tests in `tests/unit/test_trajectory_a_demonstration.py`.

## Measured evidence (run 3)

| Metric | Base | Candidate | Delta |
|---|---:|---:|---:|
| Accuracy (n=20) | 0.50 | 0.65 | +0.15 |
| Balanced accuracy | 0.50 | 0.65 | +0.15 |
| Correct-class recall | 0 / 10 | 9 / 10 | +9 |
| Incorrect-class recall | 10 / 10 | 4 / 10 | −6 |
| Valid JSON rate | 1.00 | 1.00 | 0 |

Uncertainty (Wilson 95%): base [0.2993, 0.7007], candidate [0.4329, 0.8188].
Paired McNemar: b=9, c=6, p=0.6072 — **not significant at 0.05**. The apparent
gain is compatible with sampling noise at n=20.

Training evidence: records accepted 8/8; holdout causal-LM loss 1.3759 →
1.4053 (**worse**); trainer promotion gate
`blocked_no_holdout_improvement`. Therefore the candidate was **not promoted**
by the existing gate, despite the sealed-exam accuracy improvement. This is a
genuine disagreement between a loss-based gate and task-level accuracy and is
left unresolved, not hidden.

## Replication check at n=80 (same adapter, larger sealed exam)

The replay ablation evaluated the same A adapter on all 80 sealed P1.17 cases
instead of the first 20. The measured effect did **not** replicate:

| Exam | Base | A adapter | Delta | McNemar |
|---|---:|---:|---:|---|
| First 20 cases | 0.50 | 0.65 | +0.15 | p=0.6072 |
| All 80 cases | 0.5750 | 0.6000 | +0.0250 | p=0.8957 |

The n=20 result was therefore compatible with sampling noise, as suspected. H3
is not established by either sample size. See
[`replay-ablation.md`](replay-ablation.md) for the full run.

## Limitations

- Single narrow task class, n=20, deterministic (not frontier) teacher.
- No trajectory B, no return-to-A retention check, no replay ablation.
- No statistically significant improvement; no claim of general competence.
- The internal holdout loss gate rejected the candidate.

## Reproduction

```powershell
.\.venv\Scripts\python.exe scripts\run_trajectory_a.py `
  --workspace <temp-workspace> --n-train 8 --n-exam 20 --steps 2 `
  --owner-id demo --owner-approved --output <result.json>
```

Raw evidence for run 3:
`C:\Users\TimeBronx\AppData\Local\Temp\opencode\trajectory-a-result3.json`
(local only; not published).
