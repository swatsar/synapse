# ADR-0001: Controlled sequential replay retention ablation; seeded, non-activating candidates

- **Status:** Accepted (implementation) / **scientific result: not proven**
- **Date:** 2026-12-02
- **Scope:** `synapse/development/replay.py`, `synapse/training/trainer.py`, `scripts/run_replay_ablation*.py`

## Context

Synapse Pillar III requires *measurable* lifelong retention, not assuming an
archived adapter means a skill was retained (`docs/models/routed-retention.md`,
`docs/models/replay-ablation.md`). A trajectory-B adapter alone regressed
capability A. We needed a controlled sequential single-adapter test separating
rehearsal (replay) from extra data, repeatable across seeds, honestly scored.

## Decision

1. Both `no_replay` and `replay` arms **continue from the same parent A adapter**
   via `init_adapter_path` (`PeftModel.from_pretrained(..., is_trainable=True)`);
   `get_peft_model` is **not** called again; parent + frozen base are never
   modified; a new isolated candidate is written.
2. Fail closed: missing parent → blocked `init_adapter_not_found`; load failure →
   blocked `init_adapter_load_failed`. Unchanged `holdout_loss_and_no_behavioral_
   regression` promotion gate. **No adapter is activated**; `--owner-approved`
   required.
3. `train_lora(seed=...)` → `transformers.set_seed` (fallback `torch.manual_seed`);
   `seed=None` preserves previous unseeded behavior; **per-arm RNG reset**.
   `ReplayAblationConfig` keeps `seed`, `b_train_seed`, `a_train_seed`,
   `b_exam_seed`, `gate_seed`, `bootstrap_seed` **separate** (multi-seed driver
   currently *couples* `b_train_seed=seed`+`seed=seed`).
4. `max_grad_norm` optional grad clipping; `learning_rate` passthrough; no
   schedule change by default. Replay arm has 2× examples/tokens; not
   volume-matched; replay-ratio fixed 1:1 (not swept).
5. Scoring: exact `mcnemar_exact`, paired accuracy bootstrap, Wilson, **no pooled
   claim**; `aggregate_multiseed` descriptive; multiplicity (`apply_holm_to_
   multiseed`, **`apply_global_holm`**); power (`retention_power_report`,
   `mcnemar_exact_power`, `mcnemar_exact_power_from_rows`, `sigma_diff_from_
   rows`, `paired_discordance_from_rows`); `n_seeds_total`/`n_seeds_with_data`.

## Consequences

- Honest results, **not** H4/H6 proof. Robust `b_vs_base_on_b`. `replay_vs_no_
  replay_on_a` contradicts single-run vs 3-seed. `replay_vs_base` not 3/3 global.
- `set_seed` same start ≠ realized per-arm identity (PEFT/data); power ≠ proof.
- Separate data-seed/RNG-seed factorial, volume matching, replay-ratio sweep,
  `a_train_seed`, powered ↑n remain **not run** (owner-approved GPU needed).
- See `docs/models/replay-ablation.md`, `replay-ablation-multiseed.md`.

## Verification

`pytest -q -m unit` **668 passed,1 skipped**; `-m api` **38**; `mcnemar` parity +
Monte Carlo; real GPU n=80 + 3-seed; base SHA256 `693978c7…0169b` unchanged.
