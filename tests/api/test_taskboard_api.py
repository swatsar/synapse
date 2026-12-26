"""HTTP regressions for the gated agent task board (tasker)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

pytestmark = pytest.mark.api


def _client(tmp_path, monkeypatch):
    app.state.rate_limiter.reset()
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    manager = CapabilityManager()
    for capability in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(capability)
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(WorkspaceStore(tmp_path / "workspace.sqlite3")),
    )
    register_platform_actions(service)
    monkeypatch.setattr("synapse.api.invocation_service.get_invocation_service", lambda: service)
    return TestClient(app), service, manager


def test_taskboard_full_flow_and_idempotent_posting(tmp_path, monkeypatch):
    client, _, _ = _client(tmp_path, monkeypatch)
    body = {
        "title": "Prepare release notes",
        "description": "Summarize the verified changes with file references.",
        "acceptance_criteria": ["output_contains:release"],
        "required_capabilities": ["fs:read"],
        "priority": 8,
        "source_kind": "external",
        "source_id": "other-structure",
        "external_ref": "release-2026-12",
        "metadata": {"origin": "other-structure"},
    }
    headers = {"Idempotency-Key": "post-release-notes"}
    created = client.post("/api/v1/taskboard/tasks", json=body, headers=headers)
    assert created.status_code == 200, created.text
    payload = created.json()
    task_id = payload["task"]["task_id"]
    assert payload["created"] is True
    assert payload["task"]["status"] == "open"
    assert payload["task"]["source_kind"] == "external"
    assert payload["invocation_receipt"]["action_name"] == "post"

    replay = client.post("/api/v1/taskboard/tasks", json=body, headers=headers)
    assert replay.status_code == 200
    assert replay.json()["task"]["task_id"] == task_id
    assert replay.json()["invocation_receipt"]["duplicate"] is True

    external_again = client.post(
        "/api/v1/taskboard/tasks",
        json={**body, "title": "Different title"},
    )
    assert external_again.status_code == 200
    assert external_again.json()["created"] is False
    assert external_again.json()["task"]["task_id"] == task_id

    listing = client.get("/api/v1/taskboard/tasks", params={"status": "open"})
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json()["tasks"][0]["task_id"] == task_id
    assert client.get(f"/api/v1/taskboard/tasks/{task_id}").status_code == 200
    assert client.get("/api/v1/taskboard/tasks/tb_missing").status_code == 404

    claimed = client.post(
        f"/api/v1/taskboard/tasks/{task_id}/claim",
        json={"agent_id": "agent-writer", "lease_seconds": 60},
        headers={"Idempotency-Key": "claim-1"},
    )
    assert claimed.status_code == 200, claimed.text
    lease_token = claimed.json()["lease_token"]
    assert claimed.json()["task"]["status"] == "claimed"
    assert claimed.json()["invocation_receipt"]["action_name"] == "claim"

    duplicate_claim = client.post(
        f"/api/v1/taskboard/tasks/{task_id}/claim",
        json={"agent_id": "agent-other", "lease_seconds": 60},
        headers={"Idempotency-Key": "claim-2"},
    )
    assert duplicate_claim.status_code == 409
    assert duplicate_claim.json()["detail"]["status"] == "conflict"

    message = client.post(
        f"/api/v1/taskboard/tasks/{task_id}/messages",
        json={
            "sender_kind": "agent",
            "sender_id": "agent-writer",
            "message_type": "progress",
            "body": "Drafting notes now.",
            "metadata": {"stage": "draft"},
        },
    )
    assert message.status_code == 200, message.text
    assert message.json()["invocation_receipt"]["action_name"] == "message"
    messages = client.get(f"/api/v1/taskboard/tasks/{task_id}/messages")
    assert messages.status_code == 200
    assert [item["body"] for item in messages.json()["messages"]] == ["Drafting notes now."]

    submitted = client.post(
        f"/api/v1/taskboard/tasks/{task_id}/submit",
        json={
            "agent_id": "agent-writer",
            "lease_token": lease_token,
            "result_summary": "release notes drafted",
            "evidence": {"file_exists:RELEASE_NOTES.md": True},
        },
        headers={"Idempotency-Key": "submit-1"},
    )
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["task"]["status"] == "submitted"
    assert submitted.json()["invocation_receipt"]["action_name"] == "submit"

    accepted = client.post(
        f"/api/v1/taskboard/tasks/{task_id}/accept",
        json={"note": "verified by operator"},
        headers={"Idempotency-Key": "accept-1"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["task"]["status"] == "completed"
    assert accepted.json()["task"]["accepted_by"] == "api-operator"
    assert accepted.json()["invocation_receipt"]["action_name"] == "accept"

    events = client.get(f"/api/v1/taskboard/tasks/{task_id}/events")
    assert events.status_code == 200
    assert [event["event_type"] for event in events.json()["events"]] == [
        "task_posted",
        "claimed",
        "message_added",
        "submitted",
        "accepted",
    ]


def test_taskboard_mutations_require_capability_and_secret_metadata_is_rejected(
    tmp_path, monkeypatch
):
    client, _, manager = _client(tmp_path, monkeypatch)
    manager.revoke("taskboard:write")
    try:
        denied = client.post(
            "/api/v1/taskboard/tasks",
            json={"title": "Denied", "description": "Must not be posted"},
        )
        assert denied.status_code == 403
        assert "taskboard:write" in str(denied.json()["detail"]["error"])
    finally:
        manager.grant("taskboard:write")

    secret = client.post(
        "/api/v1/taskboard/tasks",
        json={
            "title": "Secret metadata",
            "description": "Should fail validation",
            "metadata": {"api_key": "do-not-store"},
        },
    )
    assert secret.status_code == 400
    assert "secret" in secret.json()["detail"]["error"].lower()

    created = client.post(
        "/api/v1/taskboard/tasks",
        json={"title": "Rework me", "description": "Initial"},
    )
    assert created.status_code == 200
    task_id = created.json()["task"]["task_id"]
    claimed = client.post(
        f"/api/v1/taskboard/tasks/{task_id}/claim",
        json={"agent_id": "agent-1", "lease_seconds": 60},
    )
    lease_token = claimed.json()["lease_token"]
    submitted = client.post(
        f"/api/v1/taskboard/tasks/{task_id}/submit",
        json={
            "agent_id": "agent-1",
            "lease_token": lease_token,
            "result_summary": "done",
            "evidence": {},
        },
    )
    assert submitted.status_code == 200
    rejected = client.post(
        f"/api/v1/taskboard/tasks/{task_id}/reject",
        json={"reason": "needs evidence"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["task"]["status"] == "open"
    assert rejected.json()["invocation_receipt"]["action_name"] == "reject"
