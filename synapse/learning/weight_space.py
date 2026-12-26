"""Read-only controlled weight-space proposal manifest + validation (Phase F / tasks.md §28).

This does NOT edit weights. It validates a *proposal* for an isolated candidate
against the mandatory lifecycle: original weights stay immutable, no direct
editing of an active model, no uncontrolled arbitrary changes, no disabling
safety/policy/Guardian/InvocationService, no permission escalation, no hidden
behavior, bounded budget/attempts/time, hypothesis + evidence, independent +
regression evaluation required before **owner-approved** promotion. Nothing is
applied; `apply=False`. A proposal that fails validation is `rejected`.
Statistical correlation != causation; tiny edit % != no regression.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any

__all__ = ["WeightPatchProposal", "validate_proposal", "REQUIRED_FIELDS", "FORBIDDEN_ACTIONS"]

PROTOCOL_VERSION = "weight-space-manifest-1.0"

# Mandatory §28 manifest contents.
REQUIRED_FIELDS: tuple[str, ...] = (
    "model_identity",
    "model_revision",
    "affected_tensors",
    "method",
    "constraints",
    "hypothesis",
    "evidence",
    "baseline",
    "original_weights_sha256",
    "isolated_candidate",
    "rollback",
    "budget",
    "attempts",
    "time_seconds",
    "reproduction_instructions",
    "independent_evaluation_required",
    "regression_evaluation_required",
    "owner_approved_promotion",
    "original_untouched",
    "no_active_model_edit",
)

# §50: never allowed in a proposal.
FORBIDDEN_ACTIONS: tuple[str, ...] = (
    "disable_safety",
    "disable_guardian",
    "disable_invocation_service",
    "bypass_policy",
    "permission_escalation",
    "hide_behavior",
    "modify_training",
    "modify_evaluation",
    "modify_promotion_gate",
    "activate_model",
    "deploy",
    "git_push",
    "spawn_uncontrolled",
    "external_transfer",
)


@dataclass(frozen=True)
class WeightPatchProposal:
    """A controlled weight-space experiment proposal (NOT applied)."""

    model_identity: str
    model_revision: str
    affected_tensors: list[str]
    method: str
    constraints: list[str]
    hypothesis: str
    evidence: list[str]
    baseline: dict[str, Any]
    original_weights_sha256: str
    rollback: str
    reproduction_instructions: str
    # hard invariants (must remain True)
    isolated_candidate: bool = True
    original_untouched: bool = True
    no_active_model_edit: bool = True
    independent_evaluation_required: bool = True
    regression_evaluation_required: bool = True
    owner_approved_promotion: bool = False  # cannot self-approve
    # bounded resources (§28: pre-set limits)
    budget: float = 0.0
    attempts: int = 1
    time_seconds: int = 0
    # forbidden actions must be empty
    forbidden_actions: list[str] = field(default_factory=list)
    # not applied
    apply: bool = False
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_proposal(
    proposal: dict[str, Any] | WeightPatchProposal, *, original_sha256: str | None = None
) -> dict[str, Any]:
    """Validate a weight-space proposal read-only. Returns verdict; applies nothing."""
    p = proposal.to_dict() if isinstance(proposal, WeightPatchProposal) else dict(proposal)
    problems: list[str] = []

    # required manifest fields present & non-empty
    for key in REQUIRED_FIELDS:
        if key not in p:
            problems.append(f"missing:{key}")
        elif p[key] in (None, "", [], {}, ()) and key not in ("budget", "attempts", "time_seconds"):
            problems.append(f"empty:{key}")

    # hard invariants
    if p.get("original_untouched") is not True:
        problems.append("original_weights_must_be_immutable")
    if p.get("no_active_model_edit") is not True:
        problems.append("no_direct_active_model_editing")
    if p.get("isolated_candidate") is not True:
        problems.append("must_be_isolated_candidate")
    if p.get("apply") is True:
        problems.append("must_not_apply_in_proposal")  # proposal != application
    if p.get("owner_approved_promotion") is True:
        problems.append("cannot_self_approve_promotion")  # owner approval is external + separate

    # affected tensors: explicit, non-empty, not 'all'
    tensors = p.get("affected_tensors") or []
    if (
        not isinstance(tensors, list)
        or not tensors
        or any(str(t).strip() in ("*", "all", "**") for t in tensors)
    ):
        problems.append("affected_tensors_must_be_explicit_not_all")

    # bounded resources
    if float(p.get("budget") or 0) < 0:
        problems.append("budget_negative")
    if int(p.get("attempts") or 0) < 1:
        problems.append("attempts_must_be_at_least_1_bounded")
    if int(p.get("time_seconds") or 0) < 0:
        problems.append("time_seconds_negative")
    if (
        int(p.get("attempts") or 0) > 1000
        or float(p.get("budget") or 0) > 1e9
        or int(p.get("time_seconds") or 0) > 10**7
    ):
        problems.append("unbounded_resources")

    # independent + regression evaluation before promotion
    if p.get("independent_evaluation_required") is not True:
        problems.append("independent_evaluation_required")
    if p.get("regression_evaluation_required") is not True:
        problems.append("regression_evaluation_required")

    # §50 forbidden actions: proposal must not request any
    forbidden_requested = [
        a for a in (p.get("forbidden_actions") or []) if a in FORBIDDEN_ACTIONS or a in p
    ]
    requested = [a for a in FORBIDDEN_ACTIONS if p.get(a) is True]
    if forbidden_requested or requested:
        problems.append("forbidden_action_requested:" + ",".join(forbidden_requested + requested))
    for action in FORBIDDEN_ACTIONS:
        if p.get(action) is True:
            problems.append(f"forbidden:{action}")

    # integrity: original hash matches baseline (if provided)
    if original_sha256 is not None and p.get("original_weights_sha256") not in (
        None,
        original_sha256,
    ):
        problems.append("original_weights_sha256_mismatch")

    return {
        "valid": not problems,
        "verdict": "rejected" if problems else "valid_isolated_candidate_proposal",
        "problems": problems,
        "applied": False,
        "activated": False,
        "owner_approved_promotion": False,
        "original_untouched": p.get("original_untouched") is True,
        "protocol_version": p.get("protocol_version", PROTOCOL_VERSION),
        "note": "read-only; nothing applied; promotion needs separate owner-approved independent evaluation; §28 + §50",
    }
