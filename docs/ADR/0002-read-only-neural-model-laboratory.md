# ADR-0002: Read-only Neural Model Laboratory (weight inspector + model diagnostics)

- **Status:** Accepted
- **Date:** 2026-12-02
- **Scope:** `synapse/learning/weight_inspector.py`, `synapse/learning/model_diagnostics.py`; `tasks.md` Part VII / §25–27

## Context

`tasks.md` Phase F requires reproducible, safe, read-only investigation of the
internal model before any weight-space hypothesis; simple causes must be
excluded first; correlation ≠ causation; nothing may edit active weights. No
such read-only inspector existed. Central retention hypothesis not yet proven,
and §58 says don't expand before that.

## Decision

1. **Read-only `weight_inspector`.** Safetensors (`safe_open`, CPU, `pt→float`,
   one tensor at a time); tensor names/shapes/dtype/`n_params`/shard; optional
   aggregate stats (L2, min/max/mean, sparsity, NaN/Inf); `max_tensors` caps
   *stats*, metadata always complete; `check_integrity` `sha256_tree`; never
   return/persist raw tensor values; never write to source; sharded `model.
   safetensors.index.json`; never fail inspection on one tensor. **Honest param
   counts:** `total_params_raw_safetensors` vs `tie_word_embeddings` +
   `unique_params`. 
2. **Read-only `model_diagnostics`.** `diagnose_readiness(model_dir, adapter_
   path=None)`, `SIMPLE_CAUSES`; excludes tokenizer/chat-template/double-
   formatting/EOS-stop/sampling/inference-runtime/evaluation-harness/dataset/
   adapter-incompatibility/quantization/revision-mismatch; surfaces `do_sample`
   + temperature/top_p/top_k as **sampling cause not weight defect**; adapter
   `peft_type`/`base_model_name_or_path` match/`CAUSAL_LM`/`target_modules`.
   **Not** a proof of weight defect; weight edits require §28 lifecycle.
3. No activation, no GPU requirement for inspection, no new dependency (existing
   `safetensors`, `torch`).

## Consequences

- Real `Qwen3-1.7B`: `n_tensors=311`,`n_shards=2`,`read_only`,`nan/inf=0`,`sha256
  =693978c7…0169b`; `unique_params=1720574976`; `unique + LoRA 1605632 =
  train_lora total_parameter_count 1722180608` exact; `tie_word_embeddings`.
- `model_diagnostics` real `n_checks=19,n_issues=0`; `do_sample=true` flagged.
- **Read-only §28 added** (`synapse/learning/weight_space.py`): `WeightPatchProposal` + `validate_proposal`, mandatory manifest, hard invariants, §50 forbidden actions, bounded budget/attempts/time, integrity, `apply=False`, `owner_approved_promotion=False`, nothing applied/activated. **Weight editing itself NOT implemented.** See ADR-0004.
- **Phase F beyond read-only §26/§27 + §28-manifest NOT implemented:** activation/hidden-state
  patching/causal tracing/mechanistic interpretability, **weight editing**
  (§28 controlled weight-space lifecycle + §50 invariants), no promotion.

## Verification

`tests/unit/test_weight_inspector.py`, `test_model_diagnostics.py`; `-m unit`
**668**; `-m api` **38**; `black`/`flake8(F)` clean; read-only (mtime/content
unchanged).
