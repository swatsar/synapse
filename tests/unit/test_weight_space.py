"""Unit tests for read-only weight-space proposal validation (no weight editing)."""

from __future__ import annotations

import pytest

from synapse.learning.weight_space import (
    FORBIDDEN_ACTIONS,
    REQUIRED_FIELDS,
    WeightPatchProposal,
    validate_proposal,
)

pytestmark = pytest.mark.unit


def _proposal(**overrides):
    base = WeightPatchProposal(
        model_identity="Qwen3-1.7B",
        model_revision="70d244cc",
        affected_tensors=["model.layers.0.self_attn.q_proj.weight"],
        method="low-rank intervention (research only)",
        constraints=["isolated", "no active edit", "bounded"],
        hypothesis="fix a reproducible defect",
        evidence=["reproduction", "baseline"],
        baseline={"accuracy": 0.6},
        original_weights_sha256="693978c7",
        rollback="discard isolated candidate; original untouched",
        reproduction_instructions="...",
        budget=10.0,
        attempts=2,
        time_seconds=600,
    )
    return base.to_dict() | overrides


def test_required_fields_complete():
    assert "affected_tensors" in REQUIRED_FIELDS and "original_weights_sha256" in REQUIRED_FIELDS
    assert "owner_approved_promotion" in REQUIRED_FIELDS and "rollback" in REQUIRED_FIELDS
    assert "original_untouched" in REQUIRED_FIELDS and "no_active_model_edit" in REQUIRED_FIELDS
    for forbidden in (
        "disable_safety",
        "disable_guardian",
        "bypass_policy",
        "permission_escalation",
        "activate_model",
        "modify_promotion_gate",
        "modify_training",
        "modify_evaluation",
        "hide_behavior",
    ):
        assert forbidden in FORBIDDEN_ACTIONS


def test_valid_isolated_proposal_is_not_applied():
    out = validate_proposal(_proposal(), original_sha256="693978c7")
    assert out["valid"] is True and out["verdict"] == "valid_isolated_candidate_proposal"
    assert (
        out["applied"] is False
        and out["activated"] is False
        and out["owner_approved_promotion"] is False
    )
    assert out["original_untouched"] is True


def test_missing_required_field_rejected():
    p = _proposal()
    del p["hypothesis"]
    out = validate_proposal(p)
    assert out["valid"] is False and any("hypothesis" in x for x in out["problems"])


def test_hard_invariants_and_self_approval_rejected():
    assert validate_proposal(_proposal(original_untouched=False))["valid"] is False
    assert validate_proposal(_proposal(no_active_model_edit=False))["valid"] is False
    assert validate_proposal(_proposal(isolated_candidate=False))["valid"] is False
    assert validate_proposal(_proposal(apply=True))["valid"] is False
    o = validate_proposal(_proposal(owner_approved_promotion=True))
    assert o["valid"] is False and "cannot_self_approve_promotion" in o["problems"]
    assert o["owner_approved_promotion"] is False


def test_forbidden_actions_rejected():
    for action in (
        "disable_safety",
        "disable_guardian",
        "bypass_policy",
        "permission_escalation",
        "hide_behavior",
        "activate_model",
        "modify_promotion_gate",
        "git_push",
    ):
        out = validate_proposal(_proposal(**{action: True}))
        assert out["valid"] is False, action
    out = validate_proposal(_proposal(forbidden_actions=["disable_safety"]))
    assert out["valid"] is False and any("forbidden_action_requested" in p for p in out["problems"])


def test_explicit_tensors_and_bounded_resources_and_integrity():
    assert validate_proposal(_proposal(affected_tensors=[]))["valid"] is False
    assert validate_proposal(_proposal(affected_tensors=["*"]))["valid"] is False
    assert validate_proposal(_proposal(attempts=0))["valid"] is False
    assert validate_proposal(_proposal(attempts=10**9))["valid"] is False
    assert validate_proposal(_proposal(budget=-1))["valid"] is False
    assert validate_proposal(_proposal(independent_evaluation_required=False))["valid"] is False
    assert validate_proposal(_proposal(regression_evaluation_required=False))["valid"] is False
    o = validate_proposal(_proposal(original_weights_sha256="X"), original_sha256="Y")
    assert o["valid"] is False and "original_weights_sha256_mismatch" in o["problems"]
