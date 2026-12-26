"""Unit tests for read-only Epistemic Engine (section 23)."""

from __future__ import annotations

import pytest

from synapse.learning.epistemic import (
    CLAIM_STATES,
    PROVENANCE_FIELDS,
    can_become_training_knowledge,
    classify_claim,
)

pytestmark = pytest.mark.unit


def test_claim_states_and_provenance_complete():
    for s in (
        "idea",
        "hypothesis",
        "observation",
        "opinion",
        "claim",
        "evidence",
        "verified_knowledge",
        "contradictory_evidence",
        "rejected_hypothesis",
        "uncertainty",
    ):
        assert s in CLAIM_STATES
    for f in (
        "identity",
        "source",
        "provenance",
        "evidence",
        "verification_method",
        "verification_status",
        "time",
        "scope",
        "contradictions",
        "limitations",
        "revision_history",
    ):
        assert f in PROVENANCE_FIELDS


def test_classification_and_uncertainty():
    assert classify_claim(text="maybe", kind="idea")["state"] == "idea"
    assert classify_claim(text="h", kind="hypothesis")["state"] == "hypothesis"
    assert classify_claim(text="o", kind="opinion")["uncertain"] is True
    assert classify_claim(text="c")["state"] == "claim"
    assert classify_claim(text="?", kind="bogus")["state"] == "uncertainty"
    assert classify_claim(text="r", kind="rejected_hypothesis")["state"] == "rejected_hypothesis"


def test_no_absolute_truth_and_contradiction():
    out = classify_claim(
        text="x",
        kind="claim",
        evidence=["e"],
        verification_status="verified",
        domain_verified=True,
        reproducible=True,
        contradicted_by=["counter"],
    )
    assert out["state"] == "contradictory_evidence" and out["has_evidence"] is False
    assert out["absolute_truth"] is False


def test_verified_knowledge_and_training_gate():
    out = classify_claim(
        text="x",
        kind="claim",
        evidence=["e1", "e2"],
        verification_status="verified",
        domain_verified=True,
        reproducible=True,
        source="primary",
    )
    assert out["state"] == "verified_knowledge" and out["has_evidence"] is True
    assert can_become_training_knowledge(out) is True
    # user/teacher/model assertion alone insufficient
    assert can_become_training_knowledge(classify_claim(text="trust me", source="user")) is False
    # rejected hypothesis kept but not training knowledge
    assert (
        can_become_training_knowledge(
            classify_claim(
                text="no",
                kind="rejected_hypothesis",
                evidence=["e"],
                verification_status="verified",
                domain_verified=True,
                reproducible=True,
            )
        )
        is False
    )
    # contradictory not training knowledge
    assert (
        can_become_training_knowledge(
            classify_claim(
                text="x",
                evidence=["e"],
                verification_status="verified",
                domain_verified=True,
                reproducible=True,
                contradicted_by=["c"],
            )
        )
        is False
    )
