"""HTTP tests for durable long-horizon coding/computer plan coordination."""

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


def test_horizon_api_full_lifecycle_capability_and_resume(tmp_path, monkeypatch):
    client, _, manager = _client(tmp_path, monkeypatch)
    base = "/api/v1/horizon"
    actions = client.get(f"{base}/actions")
    assert actions.status_code == 200
    assert actions.json()["count"] >= 15
    assert any(
        item["action_type"] == "browser" and item["action_name"] == "navigate"
        for item in actions.json()["actions"]
    )

    objective_body = {
        "title": "Fix checkout page and verify code",
        "objective": "Use the secure browser to inspect the page and verify the fix",
        "steps": [
            {"action_type": "computer", "action_name": "inspect"},
            {
                "step_id": "open",
                "action_type": "browser",
                "action_name": "navigate",
                "params": {"action": "navigate", "url": "https://example.com/cart"},
            },
        ],
        "acceptance_criteria": ["browser screenshot captured", "tests pass"],
    }
    manager.revoke("horizon:write")
    try:
        denied = client.post(f"{base}/sessions", json=objective_body)
        assert denied.status_code == 403
        assert "horizon:write" in str(denied.json()["detail"]["error"])
    finally:
        manager.grant("horizon:write")

    created = client.post(
        f"{base}/sessions",
        json=objective_body,
        headers={"Idempotency-Key": "hz-create-1"},
    )
    assert created.status_code == 200, created.text
    created_payload = created.json()
    session_id = created_payload["session"]["session_id"]
    assert created_payload["session"]["status"] == "active"
    assert created_payload["progress"]["total_steps"] == 2
    assert created_payload["next_step"]["step"]["step_id"] == "stp_01"
    assert created_payload["next_step"]["gated_action"]["action_name"] == "inspect"
    assert created_payload["invocation_receipt"]["action_name"] == "create"
    replay = client.post(
        f"{base}/sessions",
        json=objective_body,
        headers={"Idempotency-Key": "hz-create-1"},
    )
    assert replay.status_code == 200
    assert replay.json()["invocation_receipt"]["duplicate"] is True
    assert replay.json()["session"]["session_id"] == session_id

    listed = client.get(f"{base}/sessions")
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    detail = client.get(f"{base}/sessions/{session_id}")
    assert detail.status_code == 200
    assert detail.json()["next_step"]["step"]["step_id"] == "stp_01"
    steps = client.get(f"{base}/sessions/{session_id}/steps")
    assert steps.status_code == 200 and steps.json()["count"] == 2
    assert client.get(f"{base}/sessions/{session_id}/events").status_code == 200

    recorded = client.post(
        f"{base}/sessions/{session_id}/steps/stp_01/record",
        json={
            "status": "completed",
            "result": {"os_family": "windows", "cpu_count": 8},
            "invocation_receipt": {"invocation_id": "inv-1", "success": True},
        },
        headers={"Idempotency-Key": "hz-record-1"},
    )
    assert recorded.status_code == 200, recorded.text
    assert recorded.json()["progress"]["completed_steps"] == 1
    assert recorded.json()["next_step"]["step"]["step_id"] == "open"
    assert recorded.json()["invocation_receipt"]["action_name"] == "record_step"

    checkpoint = client.post(
        f"{base}/sessions/{session_id}/checkpoint",
        json={"note": "after inspection", "state": {"decisions": ["use browser"]}},
    )
    assert checkpoint.status_code == 200, checkpoint.text
    assert checkpoint.json()["checkpoint"]["checkpoint_id"].startswith("hzcp_")
    assert checkpoint.json()["invocation_receipt"]["action_name"] == "checkpoint"
    resumed = client.get(f"{base}/sessions/{session_id}/resume")
    assert resumed.status_code == 200
    resumed_payload = resumed.json()
    assert resumed_payload["resumed"] is True
    assert resumed_payload["next_step"]["step"]["step_id"] == "open"
    assert resumed_payload["latest_checkpoint"]["note"] == "after inspection"
    assert resumed_payload["checkpoints_count"] == 1

    failed = client.post(
        f"{base}/sessions/{session_id}/steps/open/record",
        json={"status": "failed", "error": "page blocked"},
    )
    assert failed.status_code == 200
    assert failed.json()["session"]["status"] == "blocked"
    retried = client.post(
        f"{base}/sessions/{session_id}/steps/open/retry",
        json={"note": "retry after allowlist update"},
    )
    assert retried.status_code == 200
    assert retried.json()["session"]["status"] == "active"
    completed = client.post(
        f"{base}/sessions/{session_id}/steps/open/record",
        json={"status": "completed", "result": {"url": "https://example.com/cart"}},
    )
    assert completed.status_code == 200
    assert completed.json()["session"]["status"] == "completed"
    assert completed.json()["progress"]["percent_complete"] == 100.0
    after_terminal = client.post(f"{base}/sessions/{session_id}/cancel", json={"note": "late"})
    assert after_terminal.status_code == 409

    template = client.post(
        f"{base}/sessions",
        json={
            "title": "Inspect UI and check code",
            "objective": "Check https://example.com and status of coding task",
            "analysis_id": "analysis-1",
            "task_id": "code-task-1",
        },
    )
    assert template.status_code == 200, template.text
    template_steps = template.json()["steps"]
    assert [(s["action_type"], s["action_name"]) for s in template_steps] == [
        ("computer", "inspect"),
        ("browser", "navigate"),
        ("browser", "screenshot"),
        ("browser", "scrape"),
        ("code", "plan_fix"),
        ("code", "status"),
    ]
    assert client.get(f"{base}/sessions/hz_missing").status_code == 404
    assert (
        client.post(
            f"{base}/sessions",
            json={
                "title": "bad",
                "objective": "bad",
                "steps": [{"action_type": "fs", "action_name": "delete"}],
            },
        ).status_code
        == 400
    )
