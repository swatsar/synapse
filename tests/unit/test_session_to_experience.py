"""Unit tests for teaching session -> experience bridge."""
from __future__ import annotations

import pytest

from synapse.learning import TeachingSession, session_to_experience_records

pytestmark = pytest.mark.unit


def test_no_rights_returns_empty():
    s = TeachingSession(student_model="m", teacher_id="t", target_capability="c", training_usage_rights="none")
    s.add_explanation("hello")
    assert session_to_experience_records(s, verifier_passed=True, verifier_status="passed") == []


def test_no_verifier_returns_empty():
    s = TeachingSession(student_model="m", teacher_id="t", target_capability="c", training_usage_rights="distillation")
    s.add_explanation("hello")
    assert session_to_experience_records(s, verifier_passed=False, verifier_status="passed") == []


def test_converts_with_rights_and_verifier():
    s = TeachingSession(student_model="m", teacher_id="t", target_capability="c", training_usage_rights="distillation")
    s.add_explanation("explanation one")
    s.add_explanation("explanation two")
    records = session_to_experience_records(s, verifier_passed=True, verifier_status="passed")
    assert len(records) == 2
    assert all(r.verified_for_training for r in records)
    assert records[0].provenance["source"] == "teaching_session"