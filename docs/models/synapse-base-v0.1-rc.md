# Synapse-Base-v0.1-rc — model card

## Identity and provenance

- **Derived ID:** `Synapse-Base-v0.1-rc`
- **Upstream:** `Qwen/Qwen2.5-0.5B-Instruct`, Apache-2.0.
- **Lineage:** `Qwen2.5-0.5B-Instruct → Synapse-trained LoRA → merged derived checkpoint`.
- **Not from scratch.** The upstream license and attribution remain in force.
- **Not stable.** Candidate only; no public stable v0.1 release has been made.

## Training

- Backend: PEFT LoRA (`r=8`, `alpha=16`, targets `q_proj`/`v_proj`) via the
  existing `synapse.training.trainer.train_lora`.
- Trainable parameters: 540,672.
- Dataset: `synapse-base-curation-v1`, explicit first-party consent, manual
  curation, separate train/holdout/replay splits.
- Execution: trusted first-party local CPU, `production_isolation=false`; no
  model-repository code executed, no automatic downloads.
- Measured run: 1 optimizer step, `max_length=96`, lr `2e-4`, holdout loss
  3.1777 → 3.0327, wall 23.42 s.

## Merge and verification

- PEFT `merge_and_unload` into a staging directory, then atomic rename.
- 48 tensors changed versus the frozen upstream checkpoint; all finite.
- Fresh from-disk reload succeeded (0.726 s) and produced real CPU generation.
- Merged hash: `ffe6ad94411d28a036f220e968688fce9fdd880e515688e705458fb7e4a8044d`
  (from the verified experiment; recompute for any new artifact).

## Evaluation

- Suite `release-suite-v1`: 24 categories, required 8 independent holdout
  samples per category.
- Full 24×8 run (192 tasks per model) was later executed: coverage 1.0,
  overall 0.771 → 0.812, 8 improvements / 0 regressions, but statistical power
  was insufficient (8 paired samples per category vs required 20), so the
  release decision remained **`evaluation_incomplete`**. Its eight apparent
  security improvements were later found to be eight identical prompts.
- An independent sealed suite (24×20, 480 distinct tasks) was then executed:
  overall 0.456 → 0.456, 1 improvement / 1 regression (`mathematics` 0.75 →
  0.70), upper bound 0.216 > frozen margin 0.15 → **`keep_candidate`**.
- Historical four-prompt `promote` is not release authorization.
- Wilson intervals are reported per category; small samples give wide bounds.

## Capabilities supported

- Local CPU inference through the existing Transformers backend.
- Russian and English short instruction following.
- Structured JSON attempts (a harness fence-normalizer exists but a fenced
  model answer was rejected by strict validation in the earlier coding test).

## Limitations / unsupported usage

- No claim of broad non-regression; four prompts and a thin suite are not proof.
- No from-scratch pretraining; no GPU/remote training in this slice.
- No stable promotion; no quantized GGUF artifact in this release.
- Not evaluated for long-context, multi-turn safety, or production cloud use.
- Adapters from other owners are never merged into this artifact automatically.
