# Replay vs Modular Retention — Powered Multi-Seed

**Status:** Experimental. Honest, contradictory result vs the single n=80 run; no adapter activated.
**Protocol:** 1.0 · **Date:** 2026-12-02 · **Seeds:** 1, 2, 3 · n=80 + n=80 per seed.

## Research question

Does rehearsal reduce forgetting in a **sequential single adapter** (replay) vs
sequential training without replay, and is any effect robust across independent
training seeds? Distinct from the modular routed-retention question. Builds on
[`replay-ablation.md`](replay-ablation.md).

## What is different from the single n=80 run

This run uses code added **after** the single-seed result:

- `train_lora(seed=...)` → `transformers.set_seed(seed)` (fallback `torch.manual_seed`); `seed=None` keeps prior unseeded behaviour.
- **Per-arm RNG reset:** `set_seed(config.seed)` is called at the start of **each** arm, so no-replay and replay start from the same RNG state; previously arm 2 inherited RNG state after arm 1.
- `b_train_seed = seed`, and `seed = seed`: **varies B training data AND training randomness together** (cannot isolate the two sources). Per-seed RNG is coupled to per-seed data.
- `ReplayAblationConfig.seed`; nothing else changed.

**The single n=80 result was produced BEFORE this slice and was NOT seeded.** It is not retroactively changed, but it is **not apples-to-apples** with this multi-seed run.

## Pre-registered design

`scripts/run_replay_ablation_multiseed.py`; per-seed `ReplayAblationConfig`, protocol 1.0. Same as the single run, with `n_seeds=3` independent `seed ∈ {1,2,3}`; per seed: `b_train_seed=seed`, both arms share `seed`, isolated workspace `seed_<s>`. Fixed: parent trajectory-A adapter `teaching_20261201_203357__A_77001`, frozen base, `a_train_seed=77001`, `b_exam_seed=990017`, `gate_seed=77123`, exams (80 sealed P1.17 A + 80 disjoint B), `n_a_replay=8`, `n_b_train=8`, 1:1 interleave, LoRA r=8/alpha=16/dropout=0.05, 4 steps, `chat_template`, class-focused `p116`, p116_alpha=0.8, micro-batch 2, grad-accum 2, `init_adapter_path`, unchanged `holdout_loss_and_no_behavioral_regression` promotion gate. Parent/base never written; **no adapter activated**; **owner `--owner-approved` required**. `mcnemar` exact + paired accuracy bootstrap per seed; `aggregate_multiseed` descriptive across seeds; multiplicity via `apply_holm_to_multiseed` (Holm-Bonferroni); power via `retention_power_report`. No pooled significance claimed.

## Training evidence

All seeds `status=completed`. Per arm real LoRA update; frozen base hash `693978c7a65a99a7980f88d058747f5306b8b53c47f41c96477e3e19fa20169b`; `reload_forward_pass=true`; nothing activated.

## Exam results (n=80 each; accuracy)

| seed | no_replay A | replay A | no_replay B | replay B | adapter_a A | base A | base B |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 0.5125 | 0.5875 | 0.8125 | 0.7750 | 0.6000 | 0.5750 | 0.6125 |
| 2 | 0.5000 | 0.5750 | 0.7000 | 0.8250 | 0.6000 | 0.5750 | 0.6125 |
| 3 | 0.5500 | 0.6125 | 0.8750 | 0.8750 | 0.6000 | 0.5750 | 0.6125 |

## Per-seed `replay_vs_no_replay_on_a` (rehearsal effect on retained A)

| seed | Δ acc | exact McNemar p | raw significant | confirmed |
|---:|---:|---:|---|---|
| 1 | +0.0750 | 0.109375 | no | no |
| 2 | +0.0750 | 0.03125 | yes | yes |
| 3 | +0.0625 | 0.0625 | no | no |

Across seeds (`aggregate_multiseed`): mean Δ **+0.0708**, min +0.0625, max +0.0750, `negative_count=0`, `confirmed_count=1`, `significant_count=1`, median p 0.0625, `n_seeds=3`.

**Holm-Bonferroni across seeds (`apply_holm_to_multiseed`, α=0.05, family=across seeds for this key):** adjusted p `[0.125, 0.09375, 0.125]`, **rejected = none**. So per-seed raw significance (seed 2) **does not survive multiplicity**. Also note across-keys-within-seed Holm is reported separately, and a global all-keys×all-seeds correction would be stricter still.

**Multi-seed aggregate (key retention metrics, n=3 seeds):**

| key | mean Δ | min | max | confirmed_count | Holm across seeds |
|---|---:|---:|---:|---:|---|
| `replay_vs_no_replay_on_a` | +0.0708 | +0.0625 | +0.0750 | 1/3 | not rejected |
| `replay_vs_no_replay_on_b` | +0.0292 | −0.0375 | +0.1250 | 0/3 | not rejected |
| `no_replay_vs_adapter_a_on_a` | −0.0792 | −0.1000 | −0.0500 | 0/3 | not rejected |
| `replay_vs_adapter_a_on_a` | −0.0083 | −0.0250 | +0.0125 | 0/3 | not rejected |
| `no_replay_vs_base` | +0.0646 | +0.0062 | +0.1188 | 1/3 | partly |
| `replay_vs_base` | +0.1146 | +0.0875 | +0.1500 | 3/3 | per-key 3/3 BUT **not 3/3 under global Holm n=27** (seed 1 not rejected); combined; confounded) |
| `b_vs_base_on_b` | +0.2375 | +0.2375 | +0.2375 | 3/3 | rejected 3/3 |
| `routed_vs_no_replay` | +0.0667 | +0.0125 | +0.1250 | 1/3 | not rejected |
| `routed_vs_replay` | +0.0166 | −0.0188 | +0.0437 | 0/3 | not rejected |

## Reconciliation with the single unseeded n=80 result

| metric | original n=80 (unseeded, b_train_seed=88317, arm order shared RNG) | multi-seed (seeded + per-arm reset, seeds 1,2,3) |
|---|---|---|
| `replay_vs_no_replay_on_a` | **−0.0875**, p=0.0654, CI[−0.1625,−0.0125], not confirmed | **+0.0708**, Holm not rejected, per-seed all positive |
| `no_replay_vs_adapter_a_on_a` | **0.0**, p=1.0 (retained parent) | **−0.0792** (no_replay drops parent) |
| `replay_vs_adapter_a_on_a` | −0.0875, p=0.4638, not confirmed | −0.0083, not rejected |
| `no_replay_vs_base` (combined) | +0.1438, p=0.000015, confirmed | +0.0646, confirmed 1/3 |
| `replay_vs_base` (combined) | +0.1000, p=0.0090, confirmed | +0.1146, confirmed 3/3 per-seed; global Holm n=27 keeps seeds 2,3, drops seed 1 |
| `b_vs_base_on_b` | +0.2375, p=0.00055, confirmed | +0.2375, confirmed 3/3 |
| `routed_vs_no_replay` | −0.0125, p=0.8957 | +0.0667, not rejected |
| `routed_vs_replay` | +0.0312, p=0.6353 | +0.0166, not rejected |

**Conclusion.** The robust effect is **B acquisition** (`b_vs_base_on_b`, +0.2375, 3/3, holds under global Holm n=27). **Global Holm-Bonferroni across keys×seeds (n=27)** is available via `apply_global_holm`; stricter than the per-key/per-seed families. Under it, `replay_vs_base` is NOT 3/3 (seed 1 dropped) and `no_replay_vs_base` has only seed 3; my earlier per-key "replay_vs_base 3/3 rejected" must be read at the stricter global level. The **rehearsal effect on A is NOT robust**: original **negative** `replay_vs_no_replay_on_a`, multi-seed **positive but not significant after Holm**, and `no_replay` retention of the parent (`no_replay_vs_adapter_a_on_a`) flips from `0.0` to `−0.0792`. Because protocols differ (original unseeded, single `b_train_seed`, arm order shares RNG, before `seed`/per-arm reset) **and** within multi-seed rehearsal is confounded with **extra data/tokens**, **H4 (strict) and H6 are not established.** My earlier "rehearsal did not improve A retention" (single-run) must be read alongside this multi-seed contradiction.

**Confounds (all adversarial findings hold):** replay arm has 12 train examples vs 6 + 2× tokens; fixed 1:1 replay ratio; `a_train_seed` not varied; `b_train_seed` coupled to `seed`; replay optimization instability; realized per-arm dropout not provably identical (same starting RNG, different data); per-seed power for a +0.07 paired effect needs ~hundreds of cases (see `retention_power_report`, paired normal approximation, not exact McNemar); across-seed SD with n=3 is noisy; few seeds; single model; narrow formal tasks; deterministic teachers; multiplicity families separate; no global correction.

## Apply to output (no inference, no source change)

```python
import json
from synapse.development import aggregate_multiseed
from synapse.learning.retention_stats import apply_holm_to_multiseed, retention_power_report

payload = json.load(open("replay-multiseed-result.json", encoding="utf-8"))
results = payload["results"]
aggregated = payload.get("aggregated") or aggregate_multiseed(results)

apply_holm_to_multiseed(aggregated, alpha=0.05)
retention_power_report(aggregated, "replay_vs_no_replay_on_a",
                       sigma_diff=0.5, n_cases=80, alpha=0.05, power=0.8)
```

Read-only Markdown report (nothing written to source):

```powershell
.\.venv\Scripts\python.exe scripts\report_multiseed_retention.py `
  --input replay-multiseed-result.json --output retention.md `
  [--sigma-diff 0.5 --n-cases 80 --alpha 0.05 --power 0.8]
```

`sigma_diff` is **not** in `aggregated`; pass it explicitly or infer it from saved raw rows with `sigma_diff_from_rows` (`paired_discordance_from_rows` returns the paired `π_d`/`sigma_diff` model). `n_seeds_total` vs `n_seeds_with_data` are distinguished. Per-case power shown is a paired-normal approximation; **exact conditional McNemar power** is available separately via `mcnemar_exact_power` (matches `p117_stats.mcnemar_exact`, verified vs Monte Carlo).

## Reproduction

```powershell
.\.venv\Scripts\python.exe scripts\run_replay_ablation_multiseed.py `
  --workspace <temp-workspace> `
  --adapter-a <trajectory-a-adapter> --adapter-b <trajectory-b-adapter> `
  --seeds 1,2,3 --n-exam-a 80 --n-exam-b 80 --steps 4 `
  --owner-approved --output replay-multiseed-result.json
```

## Evidence copy plan (not auto-run; nothing here writes source)

- Canonical per-seed + aggregated output is written by `--output`; keep `results` + `aggregated`.
- Re-run `apply_holm_to_multiseed` / `retention_power_report`, or `scripts/report_multiseed_retention.py`, to recompute without inference.
- Copy `replay-multiseed-result.json` into gitignored `.synapse/evidence/`; keep raw per-case `rows` in `evaluations` for `build_comparisons`/`sigma_diff` recompute; verify SHA256 before/after copy; do not commit model/adapter artifacts.

## Limitations

Single model; fixed parent; one replay ratio; not seeded-reproducible in the original single run; realized per-arm RNG not provably identical; data-volume/token asymmetry; coupled seeds; n=3 seeds; no global multiplicity; conservative exact McNemar; paired-normal power approximation; no adapter activated.
