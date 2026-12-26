# ADR-0003: Multiplicity control and power for retention; honest contradiction

- **Status:** Accepted
- **Date:** 2026-12-02
- **Scope:** `synapse/learning/retention_stats.py`, `scripts/report_multiseed_retention.py`

## Context

Single-run retention was fragile; pre-registered alpha/min-effect; §55 forbid
picking criteria after results; need multiplicity + power honestly; §57 keep
seeds; replay doc says check replay actually reduces forgetting vs no replay.
Earlier claims (`replay_vs_base` 3/3) needed re-evaluation under stricter
correction; scientific honesty requires correcting myself.

## Decision

Pure, dependency-free (`statistics.NormalDist`, `math.comb`; **no scipy**)
`retention_stats`, re-reads captured evidence, **no new inference, no model
change**:

- `holm_bonferroni`; `apply_holm_to_multiseed` (two separate families);
  **`apply_global_holm`** (ONE family key×seed); `n_seeds_total` vs
  `n_seeds_with_data`.
- Power: `paired_difference_power`, `sample_size_paired`, `sample_size_seeds`
  (**paired-normal approximation, NOT exact**), `retention_power_report`;
  **`mcnemar_exact_power`** exact conditional, rejection **matches**
  `p117_stats.mcnemar_exact`, verified vs Monte Carlo;
  `mcnemar_exact_power_from_rows`; `paired_binary_sigma` (π_d);
  `paired_discordance_from_rows`; `sigma_diff_from_rows` (infer from raw rows).
- `n_cases`; `mcnemar_exact` repo test unchanged; `n_seeds` blocked-count honest.
- `scripts/report_multiseed_retention.py` read-only Markdown; UTF-8 stdout.

## Honest correction

My earlier "replay_vs_base confirmed 3/3 + Holm rejected 3/3" holds per-key but
**NOT under `apply_global_holm` n=27** (seed1 dropped; n_rejected=6; seed3
`no_replay_vs_base` + `replay_vs_base` seeds2,3; `b_vs_base_on_b` 3/3). Docs
corrected. `replay_vs_no_replay_on_a` not Holm-significant; contradicts
single-run; H4/H6 not established; `n_seeds=3` SD noisy.

## Verification

`test_retention_stats.py`,`test_report_multiseed_retention.py`; `apply_global_
holm` on real output; `-m unit` **668**; `-m api` **38**; black/flake8(F).
