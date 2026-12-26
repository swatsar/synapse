# Powered Retention Factorial — Pre-Registered Plan and Preflight

**Status:** Planning only · **blocked** · no GPU run · no adapter activated.
**Protocol:** pristine `powered-factorial-v1` · **Date:** 2026-12-02.
**Code:** `synapse/development/powered_experiment.py`,
`scripts/validate_powered_experiment.py`,
`tests/unit/test_powered_experiment.py`.

This document is a **pre-registration and a fail-closed readiness check**, not a
result. Nothing here supports H4, H6 or the central hypothesis.

## Why another experiment

The completed replay work has three inseparable confounds and one power problem:

1. **Data volume** — the rehearsal arm trains on 16 examples, the no-replay arm
   on 8, so "rehearsal" and "more optimization steps" are the same variable.
2. **A exposure** — any A data may preserve A regardless of whether it is the
   *parent* A distribution; no new-A control existed.
3. **Seed coupling** — the multi-seed runner sets `b_train_seed = seed` and
   `seed = seed`, so B data variation and training RNG variation move together;
   the run cannot separate them.
4. **Power** — at n=80 the exact McNemar test has low power for the
   pre-registered 0.05 minimum effect; the observed A deltas were contradictory
   and not Holm-significant.

## Target design (4 arms × 4 data seeds × 4 RNG seeds = 64 runs)

| arm | role | A examples | B examples | total |
|---|---|---:|---:|---:|
| `b_only` | baseline | 0 | 8 | 8 |
| `replay_old_a` | rehearsal | 8 | 8 | 16 |
| `new_a_control` | new-A control | 8 | 8 | 16 |
| `extra_b_control` | extra-B control | 0 | 16 | 16 |

- `replay_old_a` vs `new_a_control` isolates **which A examples** are rehearsed
  at equal A exposure and equal token count.
- `replay_old_a` vs `extra_b_control` isolates rehearsal from **total tokens**
  (both 16 examples) while keeping the baseline at 8.
- `replay_old_a` vs `b_only` reproduces the original comparison.
- Data seeds `88317–88320` and RNG seeds `1–4` vary **independently**.

`total examples` is a planning proxy, not a token count. A real run must record
actual tokenized lengths per arm and reject a token mismatch beyond a declared
tolerance; the preflight warns that this accounting is not implemented yet.

## Pre-registered analysis

- Primary: `replay_old_a` vs `new_a_control` on the sealed A exam.
- Secondary: `replay_old_a` vs `b_only` on A; `replay_old_a` vs
  `extra_b_control` on A; `replay_old_a` vs `b_only` on B (acquisition cost).
- One **global Holm** family over all comparisons × seed blocks (size 64 in the
  target plan). This is deliberately conservative; it does not create
  significance.
- α = 0.05, minimum meaningful delta = 0.05, target power = 0.8. No post-hoc
  endpoint changes, no holdout tuning, no pooled claim across seeds.
- Exact two-sided McNemar is computed **after** the run from saved paired rows
  (`mcnemar_exact_power_from_rows`); planning uses a paired normal
  approximation only.

Planning numbers for σ_diff = 0.5 (a conservative assumption, not a measured
value):

| quantity | value |
|---|---:|
| cases needed for δ = 0.07 | 401 |
| cases needed for δ = 0.05 | 785 |
| planned A cases | 800 |
| normal-approximation power at 800 | 0.977 |

The exact conditional power enumerates discordant counts and is too slow at
n=800 to use as a planning tool, which is why the plan labels the planning
model explicitly. A measured σ_diff from the 3-seed run must replace the 0.5
assumption before the final sample size is frozen.

## Extended sealed A exam

The extended instrument now exists (this slice) and is **not committed**: it is
an artifact the owner freezes before training.

```powershell
.\.venv\Scripts\python.exe scripts\freeze_powered_exam.py --output exam_a.json
.\.venv\Scripts\python.exe scripts\freeze_powered_exam.py --verify exam_a.json
```

- Deterministic, balanced generator `generate_extended_exam`; `n` must be a
  multiple of 8 (100 correct + 100 incorrect per operation at n=800).
- Every label is recomputed with exact `Fraction` arithmetic; generation is
  refused if any label, balance or uniqueness invariant fails.
- The exam is disjoint from the original 80-case sealed exam and from
  `training_cases` for the registered seeds `77001, 88317–88320` by
  construction (exclusion set hashed into the manifest).
- `freeze_exam_a` refuses to silently replace an existing sealed file;
  `verify_frozen_exam_a` checks the seal, the dataset hash **and** deterministic
  regeneration from the recorded seed/seeds.

Real artifact generated on 2026-12-02 in the approved temp directory
(`synapse-exam-a-800.json`, not part of the repo):

```
n=800, seed=20261202, correct=400, incorrect=400,
operations={add:200, sub:200, mul:200, div:200},
dataset_sha256=7300bb71cb337286ffdb9ae706986a0ebcf9a2cf1bc3b48460ed53a4ab1346f5,
seal_sha256=d7b7aab401b6d9bf2045432e22d87e96fd8ecf51dfa2338c92714d2adf8d94a6,
exclusion_count=120
```

That hash is an example of the current generator, not a licence to start a run.
If the generator, seeds or exclusion set changes, the exam must be re-frozen and
the new hash recorded in the plan.

## Fail-closed preflight

`preflight_powered_experiment(plan)` is read-only and performs no training,
evaluation, activation or promotion. It blocks on:

- missing `--owner-approved` acknowledgement (`owner_approval_required`);
- missing positive GPU budget (`gpu_budget_required`);
- α > 0.05, minimum effect < 0.05, target power < 0.8;
- multiplicity other than one global Holm family;
- duplicate arm names or missing baseline/rehearsal arms;
- unmatched token controls when `token_equalized` is claimed;
- fewer than two unique data or RNG seeds, or coupled data/RNG seeds for a
  powered claim;
- a runner that does not implement every arm (a **4-arm runner now exists**;
  `runner_supports_arms` must still be asserted and preflight re-checked);
- a powered claim on the 80-case sealed A exam, without an extended frozen exam
  and manifest SHA256, or underpowered at the planned n;
- any change to `holdout_loss_and_no_behavioral_regression`, planned activation
  or promotion, or holdout tuning.

```powershell
.\.venv\Scripts\python.exe scripts\validate_powered_experiment.py --stage target --format markdown
.\.venv\Scripts\python.exe scripts\validate_powered_experiment.py --plan plan.json --output report.json
```

Exit codes: `0` ready, `2` blocked, `1` invalid plan. `--stage stage1` describes
the current two-arm runner and is explicitly **descriptive and underpowered**.

### Current target-plan result (real output, 2026-12-02; updated for the 4-arm runner)

Built-in target plan (no frozen exam recorded yet; `runner_supports_arms=True`):

```
Status: BLOCKED
blockers: owner_approval_required, gpu_budget_required,
          sealed_exam_a_not_extended, sealed_exam_a_not_frozen
planned runs: 64
multiplicity family: 64
required A cases: 401 (δ=0.07) / 785 (δ=0.05)
```

Recording the frozen exam hash removes exactly the two exam blockers:

```python
plan = target_plan_with_frozen_exam("7300bb71…1346f5")
# blockers: owner_approval_required, gpu_budget_required
```

The `runner_multi_arm_unsupported` blocker appears only when a plan asserts
`runner_supports_arns=False`; a 4-arm runner now exists
(`run_powered_factorial`, below). `runner_supports_arms=True` in the plan is
still **not** proof that token matching will hold at run time — `run_powered_
factorial` re-measures tokens and `TokenMatchError` can still block.

## 4-arm runner + token accounting

`synapse/development/powered_runner.py::run_powered_factorial` implements the
four arms. It is owner-gated and fail-closed: it refuses to run unless
`owner_approved` **and** `plan.owner_approved`, `preflight` is `ready`,
`runner_supports_arms` is set, exactly 4 arms are present, the promotion gate is
unchanged, no activation/promotion is planned, holdout is not used for tuning,
and base model + parent adapter exist.

- **Decoupled seeds:** `data_seed` (case construction + new-A stream) ≠
  `rng_seed` (training RNG; never affects which cases are built) ≠
  `a_train_seed` (parent-A seed; rehearsal replays parent-A, `new_a_control`
  uses A data disjoint from parent-A and from the exam).
- **Real token accounting before training** on canonical `objective\nresponse`
  renderings using an injected `token_count_fn`; `default_token_counter` loads a
  real `transformers` tokenizer. Strict `TokenMatchPolicy(tolerance_abs=0,
  tolerance_rel=0.0)`. Claimed `token_equalized` → `TokenMatchError` if any arm
  is not token-matched. `max_pairwise_delta` is always reported.
- **Post-run actual tokens:** `supervised_tokens` read back from
  `TrainingRunEvidence.diagnostics` per arm.
- Training always goes through `TeachingTrainingPipeline` (independent
  examination, owner consent, local base model, isolated output). Per-cell
  paired exact McNemar + one **global Holm**. **No activation/promotion.**

`total examples` in `ExperimentArm` remains a planning proxy; **`token_matched`
is measured separately**, not assumed from example counts.

## Honest limits

- This is a plan plus a validator and an owner-gated runner; no GPU run has
  been executed, so it produces no scientific evidence yet.
- `total examples` is a planning proxy; real token matching is measured
  separately. Canonical rendering is not the exact chat template; post-run
  `supervised_tokens` from the trainer is authoritative. Strict token matching
  can block a `token_equalized` claim (e.g. `extra_b_control` may differ in a
  few tokens); tolerance must be declared explicitly.
- σ_diff = 0.5 is assumed, not measured; n=800 is provisional.
- The normal approximation is not exact McNemar power.
- 64 runs × 2 exams at n=800 is a real GPU cost; no budget has been approved.
- The extended exam exists and verifies, but no model has been evaluated on it;
  base-model accuracy on the new instrument is unknown until a run.
- No adapter was created, activated or promoted; the gate is unchanged.
