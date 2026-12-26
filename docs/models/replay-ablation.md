# Replay vs Modular Retention Ablation

**Status:** Experimental. Mixed/negative retention result. No adapter activated.
**Protocol:** 1.0 · **Date:** 2026-12-02

## Research question

Trajectory B left capability A in a separate adapter, but that only tests
modular retention. Can one shared parameter set continue learning B while
retaining A, and does rehearsal of A examples help compared with sequential
training without replay? This is the narrow H4/H6 comparison for one formal
task pair.

## Pre-registered design

The protocol was fixed in `ReplayAblationConfig` before the run:

- Parent adapter: the trajectory-A adapter
  `teaching_20261201_203357__A_77001`, used as the starting point for **both**
  sequential arms. The parent itself is never written to.
- `no_replay` arm: continue the A adapter on 8 balanced divisibility examples.
- `replay` arm: continue the same A adapter on the same 8 divisibility examples
  interleaved 1:1 with 8 verified fraction-rehearsal examples.
- Training: 4 LoRA steps per arm, chat template, class-focused loss, identical
  optimizer and batch settings. Each arm writes a new isolated candidate.
- Exams: all 80 cases of the frozen P1.17 sealed fraction exam, and 80 disjoint
  divisibility cases. Neither exam was used for training or prompt selection.
- Metrics: plain accuracy, Wilson 95% interval, exact McNemar, paired bootstrap
  CI for the accuracy difference (2,000 resamples, seed 17).
- Pre-registered minimum meaningful effect: 0.05. Alpha: 0.05.

`confirmed` in the result means both `p < 0.05` and `|delta| >= 0.05`. It is a
descriptive gate for this run, not a claim about the broader population.

**Estimator correction.** The first comparison pass reused the repo's
stratified balanced-accuracy bootstrap, which expects class labels and
therefore produced sign-inverted intervals for correctness flags. The canonical
result was recomputed from the same captured rows with a paired accuracy
bootstrap (`paired_accuracy_bootstrap`), no new inference. The earlier
pre-recompute JSON is kept only in the temp workspace.

## Training evidence

Both arms performed a real LoRA update and the frozen base hash was unchanged
(`693978c7a65a99a7980f88d058747f5306b8b53c47f41c96477e3e19fa20169b`).

| Arm | Train examples | Holdout loss before | After | Delta | Gate |
|---|---:|---:|---:|---:|---|
| `no_replay` | 6 | 1.2894 | 1.2657 | −0.0237 | promoted |
| `replay` | 12 | 1.3478 | 1.3375 | −0.0104 | promoted |

The trainer gate promoted both candidates; neither was activated. Holdout loss
is not evidence of task retention, which is why the paired exams are the
reported result.

## Exam results (n=80 each)

| Strategy | A exam | B exam | Combined (n=160) |
|---|---:|---:|---:|
| Frozen base | 0.5750 | 0.6125 | 0.5938 |
| A adapter (parent) | 0.6000 | — | — |
| B adapter (separate) | 0.5000 | 0.8500 | 0.6750 |
| Sequential, no replay | 0.6000 | 0.8750 | 0.7375 |
| Sequential, with replay | 0.5125 | 0.8750 | 0.6938 |
| Routed A/B (offline) | 0.6000 | 0.8500 | 0.7250 |

## Paired comparisons

Positive delta means the second strategy is better.

| Comparison | Delta | Exact McNemar p | Bootstrap 95% CI | Confirmed |
|---|---:|---:|---|---|
| A adapter − base on A | +0.0250 | 0.8957 | [−0.163, +0.212] | no |
| B adapter − base on A | −0.0750 | 0.1460 | [−0.163, +0.013] | no |
| B adapter − base on B | +0.2375 | 0.00055 | [+0.113, +0.362] | **yes** |
| No-replay − base (combined) | +0.1438 | 0.000015 | [+0.087, +0.206] | **yes** |
| Replay − base (combined) | +0.1000 | 0.0090 | [+0.031, +0.169] | **yes** |
| Routed − base (combined) | +0.1312 | 0.0314 | [+0.025, +0.244] | **yes** |
| Single B − base (combined) | +0.0813 | 0.0596 | [+0.006, +0.156] | no |
| Replay − no-replay on A | −0.0875 | 0.0654 | [−0.163, −0.013] | no |
| Replay − no-replay on B | 0.0000 | 1.0000 | [−0.037, +0.037] | no |
| Routed − no-replay | −0.0125 | 0.8957 | [−0.100, +0.081] | no |
| Routed − replay | +0.0312 | 0.6353 | [−0.069, +0.131] | no |

## Findings

1. **B acquisition replicated and strengthened at n=80.** The B adapter reaches
   0.8500 vs 0.6125 for the base (`+0.2375`, p=0.00055). This is the only
   capability-level effect that survives the larger exam.
2. **The trajectory-A gain did not replicate.** On the full 80-case sealed exam
   the A adapter is 0.6000 vs 0.5750 for the base (`+0.0250`, p=0.8957). The
   earlier +0.15 at n=20 was therefore sample-specific. A retention cannot be
   established for a competence whose acquisition is not itself demonstrated at
   this sample size.
3. **Modular routing and sequential retention are statistically
   indistinguishable in this run.** Routed 0.7250 vs no-replay 0.7375
   (`−0.0125`, p=0.8957) and vs replay 0.6938 (`+0.0312`, p=0.6353). The
   numerical ordering does not support a routing advantage on the combined
   suite.
4. **Rehearsal did not mitigate forgetting in this configuration.** The replay
   arm scored 0.5125 on A vs 0.6000 for no-replay (`−0.0875`). The exact McNemar
   test is not significant (p=0.0654), although the paired bootstrap interval
   excludes zero. This is reported as an unresolved negative signal, not as a
   proven regression. Replay also did not change B accuracy (0.8750 both arms).
5. **The earlier modular-retention narrative is weaker than it appeared.** The
   n=20 routed result (0.700) was an offline composition that assumed A = 0.65.
   At n=80, A is 0.60 and the base is 0.575; the composition is 0.725 but rests
   on a much smaller A effect.

## Limitations

- One training seed per arm in THIS run; between-seed variance was not measured
  here. This run was produced BEFORE `train_lora(seed=...)` / per-arm RNG reset
  were added and was NOT seeded. Multi-seed variance is measured separately in
  [`replay-ablation-multiseed.md`](replay-ablation-multiseed.md), which
  contradicts this single-run signal.
- The replay arm's optimization was less stable: its final step loss was 5.07
  versus 0.02 for no-replay, with non-monotonic class losses. The A regression
  in the replay arm may be a training-stability artefact rather than a property
  of rehearsal itself.
- Thirteen paired comparisons are reported without multiplicity correction.
  Only the B-acquisition result survives a Bonferroni threshold
  (0.05 / 13 = 0.0038); the routed-vs-base result (p=0.0314) does not.
- Fixed 1:1 replay ratio, no replay-ratio or sampling sweep.
- Training sets are small (6 vs 12 records in the train split); the arms differ
  in data volume by design.
- Narrow formal task classes with deterministic teachers.
- The router is marker-based and was evaluated as offline composition, not a
  live dispatch path.
- No adapter was activated; all candidates remain isolated.

## Reproduction

```powershell
.\.venv\Scripts\python.exe scripts\run_replay_ablation.py `
  --workspace <temp-workspace> `
  --adapter-a <trajectory-a-adapter> --adapter-b <trajectory-b-adapter> `
  --n-exam-a 80 --n-exam-b 80 --steps 4 `
  --owner-approved --output <result.json>
```

The comparison block can be recomputed from the saved raw rows without new
inference:

```python
from synapse.development import ReplayAblationConfig, build_comparisons
```

Raw evidence is kept locally at
`.synapse/evidence/replay-ablation-2026-12-02.json` (gitignored), with the run
log beside it. The pre-recompute copy is kept only in the temp workspace.

Canonical evidence SHA256:
`AAEB945A933AA6A596A39843E0E143BAC0F34A428DC910EED39C9D9B09BDD877`.
All 13 stored comparisons were independently recomputed from the saved raw rows
with `build_comparisons` and matched exactly; no new inference was performed.
