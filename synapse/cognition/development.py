"""Governed L1-L5 self-development policy for the ACA cognitive shell.

The architecture note separates five evolution levels:

* L1 memory (knowledge and experience),
* L2 skills (verified procedures),
* L3 adapters (trained LoRA/QLoRA specialisations),
* L4 experts (MoE / specialist blocks),
* L5 architecture (experimental structural change).

This module is a policy and preflight assessor only. It never writes memory,
registers a skill, starts training, loads an adapter, changes a promotion gate
or edits code. L3 preflight eligibility still means the change must go through
the existing owner-approved training and promotion pipeline; L4/L5 are
research-only and always blocked until a real, reviewed runtime exists.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from synapse.cognition.models import (
    CognitionValidationError,
    PROTOCOL_VERSION,
)
from synapse.cognition.validation import clean_text


class EvolutionLevel(int, Enum):
    L1_MEMORY = 1
    L2_SKILLS = 2
    L3_ADAPTERS = 3
    L4_EXPERTS = 4
    L5_ARCHITECTURE = 5


_LEVEL_BY_NAME = {
    "memory": EvolutionLevel.L1_MEMORY,
    "skills": EvolutionLevel.L2_SKILLS,
    "skill": EvolutionLevel.L2_SKILLS,
    "adapters": EvolutionLevel.L3_ADAPTERS,
    "adapter": EvolutionLevel.L3_ADAPTERS,
    "experts": EvolutionLevel.L4_EXPERTS,
    "expert": EvolutionLevel.L4_EXPERTS,
    "architecture": EvolutionLevel.L5_ARCHITECTURE,
}

EVOLUTION_POLICY: tuple[dict[str, Any], ...] = (
    {
        "level": "L1",
        "level_number": 1,
        "name": "memory",
        "description": ("Knowledge and experience storage/consolidation; no weight changes."),
        "implementation": "implemented_gated",
        "supported": True,
        "changes_weights": False,
        "requires_owner_approval": False,
        "requires_isolated_training": False,
        "requires_verification": False,
        "status": (
            "memory writes and consolidation go through cognition/* gated "
            "actions; deletion is a record tombstone, not neural unlearning"
        ),
    },
    {
        "level": "L2",
        "level_number": 2,
        "name": "skills",
        "description": ("Verified procedural skills; must not grant new capabilities."),
        "implementation": "policy_only",
        "supported": True,
        "changes_weights": False,
        "requires_owner_approval": False,
        "requires_isolated_training": False,
        "requires_verification": True,
        "status": (
            "assessment only; no automatic skill registration exists and any "
            "skill must stay capability-neutral"
        ),
    },
    {
        "level": "L3",
        "level_number": 3,
        "name": "adapters",
        "description": ("Trained LoRA/QLoRA adapter candidates with isolated evaluation."),
        "implementation": "gated_training_pipeline_activation_blocked",
        "supported": True,
        "changes_weights": True,
        "requires_owner_approval": True,
        "requires_isolated_training": True,
        "requires_verification": True,
        "status": (
            "preflight only; training/promotion use the existing owner-gated "
            "pipeline and promotion gate unchanged"
        ),
    },
    {
        "level": "L4",
        "level_number": 4,
        "name": "experts",
        "description": "Adding or optimizing specialised MoE experts.",
        "implementation": "research_only",
        "supported": False,
        "changes_weights": True,
        "requires_owner_approval": True,
        "requires_isolated_training": True,
        "requires_verification": True,
        "status": "blocked: no expert-training/runtime infrastructure exists",
    },
    {
        "level": "L5",
        "level_number": 5,
        "name": "architecture",
        "description": "Experimental changes to the computational architecture.",
        "implementation": "research_only",
        "supported": False,
        "changes_weights": True,
        "requires_owner_approval": True,
        "requires_isolated_training": True,
        "requires_verification": True,
        "status": "blocked: research-only, no self-modifying architecture path",
    },
)

_POLICY_BY_LEVEL = {EvolutionLevel(item["level_number"]): item for item in EVOLUTION_POLICY}


def evolution_policy() -> list[dict[str, Any]]:
    """Return a copy of the static L1-L5 policy table."""
    return [
        {**item, "auto_apply": False, "protocol_version": PROTOCOL_VERSION}
        for item in EVOLUTION_POLICY
    ]


def _coerce_level(value: Any) -> EvolutionLevel:
    if isinstance(value, EvolutionLevel):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        try:
            return EvolutionLevel(value)
        except ValueError as exc:
            raise CognitionValidationError(f"unsupported evolution level: {value}") from exc
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in _LEVEL_BY_NAME:
            return _LEVEL_BY_NAME[raw]
        normalized = raw.upper()
        if normalized.startswith("L"):
            digits = normalized[1:]
            if digits.isdigit():
                try:
                    return EvolutionLevel(int(digits))
                except ValueError as exc:
                    raise CognitionValidationError(f"unsupported evolution level: {value}") from exc
        if raw.isdigit():
            try:
                return EvolutionLevel(int(raw))
            except ValueError as exc:
                raise CognitionValidationError(f"unsupported evolution level: {value}") from exc
    raise CognitionValidationError(f"unsupported evolution level: {value}")


def _string_list(values: Any, field: str, *, max_items: int, max_chars: int) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise CognitionValidationError(f"{field} must be a list of strings")
    result: list[str] = []
    for item in values:
        result.append(clean_text(item, field, max_chars, required=True))
    if len(result) > max_items:
        raise CognitionValidationError(f"{field} allows at most {max_items} items")
    return tuple(result)


@dataclass(frozen=True)
class EvolutionProposal:
    level: EvolutionLevel
    title: str
    description: str
    evidence_refs: tuple[str, ...] = ()
    target: str = ""
    risk_level: int = 1
    rollback_plan: str = ""
    tests: tuple[str, ...] = ()
    proposal_id: str = field(default_factory=lambda: f"evo_{uuid.uuid4().hex[:16]}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "level": self.level.name,
            "level_number": int(self.level),
            "title": self.title,
            "description": self.description,
            "evidence_refs": list(self.evidence_refs),
            "target": self.target,
            "risk_level": self.risk_level,
            "rollback_plan": self.rollback_plan,
            "tests": list(self.tests),
            "protocol_version": PROTOCOL_VERSION,
        }


def _coerce_proposal(value: EvolutionProposal | Mapping[str, Any]) -> EvolutionProposal:
    if isinstance(value, EvolutionProposal):
        raw: Mapping[str, Any] = {
            "level": value.level,
            "title": value.title,
            "description": value.description,
            "evidence_refs": value.evidence_refs,
            "target": value.target,
            "risk_level": value.risk_level,
            "rollback_plan": value.rollback_plan,
            "tests": value.tests,
            "proposal_id": value.proposal_id,
        }
    elif isinstance(value, Mapping):
        raw = value
    else:
        raise CognitionValidationError("proposal must be an object")
    level = _coerce_level(raw.get("level"))
    title = clean_text(raw.get("title"), "title", 240, required=True)
    description = clean_text(raw.get("description"), "description", 10_000, required=True)
    evidence_refs = _string_list(
        raw.get("evidence_refs"), "evidence_refs", max_items=50, max_chars=500
    )
    target = clean_text(raw.get("target"), "target", 200)
    risk_raw = raw.get("risk_level", 1)
    if not isinstance(risk_raw, int) or isinstance(risk_raw, bool):
        raise CognitionValidationError("risk_level must be an integer")
    if not 1 <= risk_raw <= 5:
        raise CognitionValidationError("risk_level must be between 1 and 5")
    rollback_plan = clean_text(raw.get("rollback_plan"), "rollback_plan", 4_000)
    tests = _string_list(raw.get("tests"), "tests", max_items=50, max_chars=500)
    proposal_id_raw = clean_text(raw.get("proposal_id"), "proposal_id", 128)
    proposal_id = proposal_id_raw or f"evo_{uuid.uuid4().hex[:16]}"
    return EvolutionProposal(
        level=level,
        title=title,
        description=description,
        evidence_refs=evidence_refs,
        target=target,
        risk_level=risk_raw,
        rollback_plan=rollback_plan,
        tests=tests,
        proposal_id=proposal_id,
    )


def assess_evolution(
    proposal: EvolutionProposal | Mapping[str, Any],
    *,
    owner_approved: bool = False,
    isolated_training: bool = False,
    evaluation_passed: bool = False,
    regression_passed: bool = False,
    holdout_passed: bool = False,
    rollback_ready: bool = False,
    promotion_gate_unchanged: bool = True,
) -> dict[str, Any]:
    """Assess one evolution proposal against the non-negotiable gates.

    The result is advisory: ``applied`` is always false and L3+ eligibility
    only means the proposal may enter the existing owner-approved training and
    promotion review. Nothing is trained, activated or self-modified here.
    """
    item = _coerce_proposal(proposal)
    level = item.level
    policy = _POLICY_BY_LEVEL[level]
    gates = {
        "evidence_present": bool(item.evidence_refs),
        "owner_approved": bool(owner_approved),
        "isolated_training": bool(isolated_training),
        "evaluation_passed": bool(evaluation_passed),
        "regression_passed": bool(regression_passed),
        "holdout_passed": bool(holdout_passed),
        "rollback_ready": bool(rollback_ready),
        "rollback_plan_present": bool(item.rollback_plan),
        "promotion_gate_unchanged": bool(promotion_gate_unchanged),
    }
    reasons: list[str] = []
    if not gates["evidence_present"]:
        reasons.append("evidence_required")
    supported = bool(policy["supported"])
    decision = "blocked"
    requires_existing_gate = False
    implementation = str(policy["implementation"])
    if level is EvolutionLevel.L1_MEMORY:
        decision = "eligible" if not reasons else "blocked"
    elif level is EvolutionLevel.L2_SKILLS:
        if not gates["evaluation_passed"]:
            reasons.append("evaluation_verified_required")
        decision = "eligible_for_review" if not reasons else "blocked"
    elif level is EvolutionLevel.L3_ADAPTERS:
        requires_existing_gate = True
        if not gates["owner_approved"]:
            reasons.append("owner_approval_required")
        if not gates["isolated_training"]:
            reasons.append("isolated_training_required")
        if not gates["evaluation_passed"]:
            reasons.append("evaluation_required")
        if not gates["regression_passed"]:
            reasons.append("regression_check_required")
        if not gates["holdout_passed"]:
            reasons.append("holdout_check_required")
        if not gates["rollback_ready"]:
            reasons.append("rollback_artifact_required")
        if not gates["rollback_plan_present"]:
            reasons.append("rollback_plan_required")
        if not gates["promotion_gate_unchanged"]:
            reasons.append("promotion_gate_must_remain_unchanged")
        decision = "eligible_for_promotion_review" if not reasons else "blocked"
    else:
        requires_existing_gate = True
        reasons.insert(0, "research_only_runtime_not_implemented")
        if not gates["owner_approved"]:
            reasons.append("owner_approval_required")
        if not gates["isolated_training"]:
            reasons.append("isolated_training_required")
        if not gates["evaluation_passed"]:
            reasons.append("evaluation_required")
        if not gates["regression_passed"]:
            reasons.append("regression_check_required")
        if not gates["holdout_passed"]:
            reasons.append("holdout_check_required")
        if not gates["rollback_ready"]:
            reasons.append("rollback_artifact_required")
        if not gates["promotion_gate_unchanged"]:
            reasons.append("promotion_gate_must_remain_unchanged")
        decision = "blocked"
    return {
        "proposal": item.to_dict(),
        "level": level.name,
        "level_number": int(level),
        "level_name": policy["name"],
        "decision": decision,
        "reasons": reasons,
        "supported": supported,
        "implementation": implementation,
        "auto_apply": False,
        "applied": False,
        "changes_weights": bool(policy["changes_weights"]),
        "changes_promotion_gate": False,
        "grants_capabilities": False,
        "requires_owner_approval": bool(policy["requires_owner_approval"]),
        "requires_existing_promotion_gate": requires_existing_gate,
        "gates": gates,
        "risk_level": item.risk_level,
        "note": (
            "assessment only; nothing is trained, activated, registered or "
            "promoted, and the promotion gate is unchanged"
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


__all__ = [
    "EVOLUTION_POLICY",
    "EvolutionLevel",
    "EvolutionProposal",
    "PROTOCOL_VERSION",
    "assess_evolution",
    "evolution_policy",
]
