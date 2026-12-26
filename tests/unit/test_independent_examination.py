"""Unit tests for teacher-free independent examination."""
from __future__ import annotations

import pytest

from synapse.development import independent_examine
from synapse.learning import TeachingSession, session_to_experience_records

pytestmark = pytest.mark.unit


def _session() -> TeachingSession:
    s = TeachingSession(
        student_model="local-1.7b",
        teacher_id="external",
        target_capability="fraction arithmetic",
        training_usage_rights="distillation",
    )
    s.add_independent_evidence("deterministic validator passed", source="validator", passed=True)
    return s


def _holdout(passed: bool, *, assisted: bool = False) -> dict:
    return {"task": "unseen", "passed": passed, "teacher_assisted": assisted}


def test_independent_exam_passes_only_with_model_only_evidence():
    session = _session()
    result = independent_examine(
        session,
        holdout_results=[_holdout(True), _holdout(True), _holdout(True)],
        baseline=0.6,
    )
    assert result.passed is True
    assert result.model_only_score == 1.0
    assert result.teacher_dependency == 0.0
    assert result.holdout_count == 3
    assert result.reasons == ()


def test_assisted_success_does_not_count_as_competence():
    session = _session()
    result = independent_examine(
        session,
        holdout_results=[
            _holdout(False),
            _holdout(False),
            _holdout(False),
            _holdout(True, assisted=True),
            _holdout(True, assisted=True),
        ],
    )
    assert result.passed is False
    assert result.model_only_score == 0.0
    assert result.assisted_score > result.model_only_score
    assert any("model-only" in reason for reason in result.reasons)


def test_no_independent_evidence_fails():
    session = TeachingSession(target_capability="x")
    result = independent_examine(session, holdout_results=[_holdout(True)] * 3)
    assert result.passed is False
    assert any("independent verifier" in reason for reason in result.reasons)


def test_regression_beyond_margin_fails():
    session = _session()
    result = independent_examine(
        session,
        holdout_results=[{"task": "unseen", "score": 0.8}] * 3,
        baseline=0.95,
        max_regression=0.1,
    )
    assert result.passed is False
    assert any("regressed" in reason for reason in result.reasons)


def test_experience_bridge_requires_passing_examination():
    session = _session()
    session.add_explanation("verified explanation")
    passing = independent_examine(session, holdout_results=[_holdout(True)] * 3)
    failing = independent_examine(session, holdout_results=[_holdout(False)] * 3)

    assert session_to_experience_records(
        session,
        verifier_passed=True,
        verifier_status="passed",
        examination=failing,
    ) == []
    records = session_to_experience_records(
        session,
        verifier_passed=True,
        verifier_status="passed",
        examination=passing,
    )
    assert len(records) == 1
    assert records[0].provenance["examination_id"] == passing.examination_id
