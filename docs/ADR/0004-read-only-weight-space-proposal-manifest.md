# ADR-0004: Read-only weight-space proposal manifest + validation (no weight editing)

- **Status:** Accepted (proposal layer only)
- **Date:** 2026-12-02
- **Scope:** `synapse/learning/weight_space.py`; `tasks.md` §28 + §50

## Context

§28 requires controlled weight-space research: a defect reproduced, hypothesis,
approved isolated candidate, bounded experiment, independent + regression
evaluation, owner-approved promotion; original weights immutable; no direct
active-model editing; no uncontrolled change; no safety/policy disabling; no
permission escalation; no hidden behavior; pre-set compute/attempts/time limits;
manifest. §50 forbids self-approval, self-promotion, bypassing Guardian/
InvocationService, etc. We must NOT edit weights.

## Decision

`synapse/learning/weight_space.py`, pure, read-only, **applies nothing**:

- `WeightPatchProposal` (frozen dataclass) + `to_dict`.
- `validate_proposal(...) -> verdict` (`valid_isolated_candidate_proposal` vs
  `rejected`, `problems`, `applied=false`, `activated=false`,
  `owner_approved_promotion=false`, `original_untouched`, protocol version).
- `REQUIRED_FIELDS` (§28 manifest: model identity/revision, affected tensors,
  method, constraints, hypothesis, evidence, baseline, original SHA256,
  isolated candidate, rollback, budget, attempts, time, reproduction,
  independent + regression evaluation required, owner_approved_promotion,
  original_untouched, no_active_model_edit).
- `FORBIDDEN_ACTIONS` (§50: disable safety/Guardian/InvocationService, bypass
  policy, permission escalation, hide behavior, modify training/evaluation/
  promotion gate, activate model, deploy, git push, spawn uncontrolled, external
  transfer). Requesting any → rejected.
- Hard invariants: original immutable, no active edit, isolated candidate,
  `apply=false`, **cannot self-approve promotion**, explicit non-empty non-`*`
  tensors, bounded budget/attempts/time, independent + regression eval required,
  `original_weights_sha256` match (if given).
- `apply=False`, `owner_approved_promotion=False`, `activated=False`.
- **No weight editing, no active-model change, no promotion, no Guardian/
  InvocationService bypass, no new dependency.** No claim correlation=cause.

## Verification

`tests/unit/test_weight_space.py` **6 passed**; `-m unit` **674**; `-m api`
**38**; black + flake8(F) clean.
