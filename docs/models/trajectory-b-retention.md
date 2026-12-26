# Trajectory B and Modular Retention Check

**Status:** Experimental, negative retention result, not statistically significant.
**Protocol:** 1.0 · **Date:** 2026-12-02

## Research question

After acquiring capability A (fraction-verdict), does a second user trajectory
B (divisibility-by-7 verdict) acquire a new measurable capability, and what
happens to capability A when the B adapter is used?

This checks H1 (different trajectories) and H6 (modular retention), not H4
in its strict sequential-single-parameter form.

## Design

- Same frozen base `Qwen--Qwen3-1.7B`, SHA-256 tree
  `693978c7a65a99a7980f88d058747f5306b8b53c47f41c96477e3e19fa20169b`
  (unchanged after all runs).
- Teacher B: deterministic modular solver; exact `number % 7` labels; no
  external LLM and no hidden reasoning traces.
- B training: 8 balanced cases (4 true / 4 false), seeded 88317.
- B exam: 20 unseen cases, seeded 990017, disjoint from training by number.
- Two isolated LoRA adapters from the same base. No adapter was activated.
- A reference accuracy taken from the earlier trajectory-A run (0.65 on 20
  sealed P1.17 cases), not re-measured in this run.

## Results

| Evaluation | Accuracy | Balanced | Correct recall | Incorrect recall |
|---|---:|---:|---:|---:|
| Base on B exam | 0.55 | 0.55 | 9/10 | 2/10 |
| Adapter A on B exam | 0.50 | 0.50 | 10/10 | 0/10 |
| Adapter B on B exam | 0.75 | 0.75 | 7/10 | 8/10 |

B gain: +0.20 accuracy. Wilson 95%: base [0.3421, 0.7418], B [0.5313, 0.8881].
McNemar b=6, c=2, p=0.2891 — **not significant**.

### Return to A

| Evaluation | Accuracy |
|---|---:|
| Adapter A on A exam (previous run) | 0.65 |
| Adapter B on A exam (this run) | 0.50 |
| Delta | **−0.15** |

This is a **negative retention result**: the B adapter alone loses part of
capability A. Capability A is still available through its own adapter, but an
archived adapter is not proof that the currently used adapter retained the
skill. Routing would be required to recover it, and that routing was not part
of this experiment.

Trainer evidence for B: 8/8 records accepted, holdout loss 1.2943 → 1.2878,
gate `holdout_loss_and_no_behavioral_regression`, status `promoted` — this is
only the candidate-level decision; nothing was activated.

### Replication at n=80

The replay ablation re-evaluated the same B adapter on 80 disjoint B cases:
base 0.6125 → B adapter 0.8500 (+0.2375, McNemar p=0.00055). The B gain
replicates and is stronger on the larger exam. The A-side numbers in this file
remain n=20; see [`replay-ablation.md`](replay-ablation.md).

## Limitations

- Modular adapters, not sequential fine-tuning of one parameter set.
- Deterministic teachers; no frontier model consulted.
- Small samples, no significance claim, no replay ablation.
- A reference accuracy came from a previous run rather than a fresh paired
  evaluation in the same process.

## Reproduction

```powershell
.\.venv\Scripts\python.exe scripts\run_trajectory_b.py `
  --workspace <temp-workspace> --adapter-a <adapter-A-dir> `
  --a-reference-accuracy 0.65 --n-train 8 --n-exam 20 --steps 2 `
  --owner-id demo --owner-approved --output <result.json>
```

Raw evidence (local only):
`C:\Users\TimeBronx\AppData\Local\Temp\opencode\trajectory-b-result.json`.
