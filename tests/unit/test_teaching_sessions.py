"""Unit tests for Interactive Teacher-Student sessions (Pillar II)."""
from __future__ import annotations

import pytest

from synapse.learning import TeachingSession, TeachingSessionStore

pytestmark = pytest.mark.unit


def test_session_roundtrip():
    store = TeachingSessionStore(":memory:")
    s = TeachingSession(student_model="qwen-1.7b", teacher_id="gpt-4", target_capability="rust")
    s.add_question("Why is this approach better?")
    s.add_explanation("Because of X")
    store.save(s)
    loaded = store.get(s.session_id)
    assert loaded is not None
    assert loaded.student_questions[0]["text"] == "Why is this approach better?"
    assert loaded.teacher_explanations[0]["text"] == "Because of X"
    store.close()


def test_complete_and_list():
    store = TeachingSessionStore(":memory:")
    s = TeachingSession(student_model="m", teacher_id="t", target_capability="c")
    store.save(s)
    from synapse.learning.sessions import SessionStatus

    s.completion_status = SessionStatus.COMPLETED
    store.save(s)
    assert len(store.list_sessions(status="completed")) == 1
    assert len(store.list_sessions(status="open")) == 0
    assert store.delete(s.session_id) is True
    store.close()


def test_session_evidence_helpers_and_summary():
    s = TeachingSession(student_model="m", teacher_id="t", target_capability="c")
    s.add_question("why?", author="deterministic_template")
    s.add_explanation("because")
    s.add_demonstration("solved example", source="teacher")
    s.add_artifact("patch.diff", content_hash="abc")
    s.add_independent_evidence("unit test", source="pytest", passed=True)
    s.add_practice_result("unseen", passed=True, model_only_score=0.9)
    s.add_practice_result("guided", passed=True, teacher_assisted=True)
    s.note_misconception("off by one")

    summary = s.verification_summary()
    assert summary["verified"] is True
    assert summary["student_authored_questions"] == 0
    assert summary["independent_evidence_passed"] == 1
    assert summary["independent_practice_passed"] == 1
    assert s.misconceptions == ["off by one"]

    store = TeachingSessionStore(":memory:")
    store.save(s)
    loaded = store.get(s.session_id)
    assert loaded is not None
    assert loaded.independent_examination is None
    assert loaded.practice_results[0]["model_only_score"] == 0.9
    store.close()


def test_session_provenance_fields():
    s = TeachingSession(student_model="m", teacher_id="t", target_capability="c", privacy_status="restricted", training_usage_rights="none")
    d = s.to_dict()
    assert d["privacy_status"] == "restricted"
    assert d["training_usage_rights"] == "none"
    assert "session_id" in d