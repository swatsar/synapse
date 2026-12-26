# Gated Teaching-to-LoRA Pipeline: Integration Smoke

**Status:** Verified integration, **not** a scientific result.
**Protocol:** 1.0
**Date:** 2026-12-02

## Purpose

Prove that the audited pipeline can drive a **real** LoRA parameter update from
a teaching session into an isolated candidate adapter, under explicit gates,
without modifying the active model. The teaching material and examiner verdict
are synthetic fixtures, so this run does **not** demonstrate H2, H3 or H4.

## Gates applied

- `owner_approved=True` and vector `training_permissions.allow_training=True`.
- Independent examination passed; teacher-assisted results are not scored.
- Training usage rights: `synthetic_training_data`.
- Frozen local base model with a verified identity.

## Model and resources

| Item | Value |
|---|---|
| Base model | `Qwen--Qwen3-1.7B` (Qwen3ForCausalLM, 1,722,180,608 parameters) |
| Base SHA-256 (tree) | `693978c7a65a99a7980f88d058747f5306b8b53c47f41c96477e3e19fa20169b` |
| Base integrity after run | unchanged, hash recomputed and matched |
| GPU | NVIDIA GeForce RTX 3060, 12 GB |
| Optimizer steps | 1 |
| Trainable LoRA parameters | 1,605,632 |
| Adapter artifact | `adapter_model.safetensors`, 6,437,272 bytes |

## Dataset

- 8 synthetic verified explanations about fraction arithmetic.
- Frozen snapshot `ds_687feab15b3645a5a53bc1f303477e6f`.
- Snapshot manifest SHA-256 `17822b9c8022b4883bd4894dae2160c0c1ddc98b0c689314c138b28effd5f722`.
- Train/dev/holdout splits created by `DatasetSnapshotStore`, no overlap.

## Measured evidence

| Metric | Before | After |
|---|---:|---:|
| Holdout causal-LM loss | 4.919477 | 4.823173 |
| Final training loss | — | 4.391461 |
| Behavioral probes passed | 3 / 3 | 3 / 3 |
| LoRA delta norm | — | 0.165853 |
| Nonzero gradient entries | — | 688,128 |
| Reload forward pass | — | true |

Trainer gate: `holdout_loss_and_no_behavioral_regression`; candidate status
`promoted`. **This is the trainer's candidate-level decision only.** No adapter
was activated, no Lineage record was promoted, and the base model was not
changed.

## Limitations

- Fixture teaching material and fixture examiner verdict: no genuine teacher
  interaction, no student-authored questions measured for usefulness.
- One optimizer step; improvement in loss is not evidence of a new competence.
- No trajectory A → B → return-to-A, no frozen regression suite, no sealed
  holdout competence exam after training.
- The candidate lives in a temporary workspace; it is deliberately not part of
  production state.

## Reproduction

```powershell
.\.venv\Scripts\python.exe scripts\teaching_pipeline_smoke.py `
  --workspace C:\Users\TimeBronx\AppData\Local\Temp\synapse-pipeline-smoke `
  --steps 1
```

The script prints the full machine-checkable evidence as JSON. Use `--output`
to persist it. Expect several minutes for model loading on this workstation.
