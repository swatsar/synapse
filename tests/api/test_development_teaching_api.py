from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import get_invocation_service
from synapse.development import DevelopmentVectorStore

pytestmark = pytest.mark.api


def _client(monkeypatch, tmp_path):
    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    return TestClient(app)


def test_development_vector_goals_gaps_and_curriculum(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        created = client.put(
            "/api/v1/development/vector",
            json={
                "owner_id": "u1",
                "domains": ["software"],
                "learning_priorities": ["learn Rust ownership"],
            },
        )
        assert created.status_code == 200
        assert created.json()["invocation_receipt"]["action_name"] == "upsert_vector"

        goal = client.post(
            "/api/v1/development/goals?owner_id=u1",
            json={
                "statement": "debug async cancellation",
                "priority": 0.9,
            },
        )
        assert goal.status_code == 200
        assert goal.json()["invocation_receipt"]["action_name"] == "add_goal"

        gaps = client.post(
            "/api/v1/development/gaps/detect?owner_id=u1",
            json=[{"task": "cancel task", "success": False, "confidence": 0.1}],
        )
        assert gaps.status_code == 200
        assert gaps.json()["gaps"]
        assert gaps.json()["invocation_receipt"]["action_name"] == "detect_gaps"

        curriculum = client.get("/api/v1/development/curriculum?owner_id=u1")
        assert curriculum.status_code == 200
        plan = curriculum.json()["curriculum"]
        assert plan is not None
        assert plan["objective"]["statement"] == "debug async cancellation"
        assert plan["evaluation_criteria"]["require_independent_exam"] is True


def test_teaching_session_examination_over_http(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        created = client.post(
            "/api/v1/teaching/sessions",
            json={
                "student_model": "qwen-local",
                "teacher_id": "external",
                "target_capability": "fractions",
                "training_usage_rights": "none",
            },
        )
        assert created.status_code == 200
        assert created.json()["invocation_receipt"]["action_name"] == "create_session"
        session_id = created.json()["session"]["session_id"]

        question = client.post(
            f"/api/v1/teaching/sessions/{session_id}/questions",
            json={"question": "why?", "author": "student"},
        )
        assert question.status_code == 200
        assert question.json()["invocation_receipt"]["action_name"] == "add_question"

        examined = client.post(
            f"/api/v1/teaching/sessions/{session_id}/examine",
            json={
                "holdout_results": [{"task": "unseen", "passed": True}] * 3,
                "baseline": 0.5,
            },
        )
        assert examined.status_code == 200
        assert examined.json()["invocation_receipt"]["action_name"] == "examine"
        assert examined.json()["examination"]["passed"] is False
        assert session_id in [
            s["session_id"] for s in client.get("/api/v1/teaching/sessions").json()["sessions"]
        ]


def test_get_vector_and_gap_detection_do_not_persist(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        response = client.get("/api/v1/development/vector?owner_id=ghost")
        assert response.status_code == 200
        detected = client.post(
            "/api/v1/development/gaps/detect?owner_id=ghost",
            json=[{"task": "unknown", "success": False}],
        )
        assert detected.status_code == 200
        assert detected.json()["gaps"]
        store = DevelopmentVectorStore(Path(tmp_path) / ".synapse" / "development.sqlite3")
        try:
            assert store.list_vectors() == []
        finally:
            store.close()


def test_development_mutation_is_denied_when_capability_is_revoked(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        service = get_invocation_service()
        manager = service.capability_manager
        manager.revoke("goal:manage")
        try:
            response = client.post(
                "/api/v1/development/goals?owner_id=u1",
                json={
                    "statement": "must not be persisted",
                },
            )
            assert response.status_code == 403
            assert response.json()["detail"]["status"] == "denied"
            store = DevelopmentVectorStore(Path(tmp_path) / ".synapse" / "development.sqlite3")
            try:
                assert store.list_vectors() == []
            finally:
                store.close()
        finally:
            manager.grant("goal:manage")
