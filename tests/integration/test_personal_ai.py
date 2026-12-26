"""Personal AI profile, long-horizon goals and local computer inspection."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import InvocationRequest, Principal
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES


def build(tmp_path):
    manager = CapabilityManager()
    for capability in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(capability)
    store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
    )
    register_platform_actions(service)
    return service, store


def principal(tmp_path, name="api-operator", tenant="local"):
    return Principal(
        principal_id=name,
        tenant_id=tenant,
        capabilities=DEFAULT_OPERATOR_CAPABILITIES,
        workspace_root=tmp_path,
    )


def invoke(service, principal_, action_type, action_name, params, key=None):
    import asyncio

    return asyncio.run(
        service.invoke(
            InvocationRequest(
                principal=principal_,
                action_type=action_type,
                action_name=action_name,
                params=params,
                idempotency_key=key,
            )
        )
    )


@pytest.fixture
def gated(tmp_path, monkeypatch):
    service, store = build(tmp_path)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service", lambda: service
    )
    monkeypatch.setattr(app.state, "container", None, raising=False)
    monkeypatch.setattr(app.state, "invocation_service", service, raising=False)
    return service, store, TestClient(app)


def test_profile_is_owner_bound_and_persistent(gated, tmp_path):
    service, store, client = gated
    updated = client.put(
        "/api/v1/platform/profile",
        json={"display_name": "Alice", "preferences": {"theme": "dark"}},
    )
    assert updated.status_code == 200
    assert updated.json()["profile"]["display_name"] == "Alice", updated.json()

    fetched = client.get("/api/v1/platform/profile").json()["profile"]
    assert fetched["preferences"] == {"theme": "dark"}

    other = principal(tmp_path, name="bob")
    foreign = invoke(service, other, "personal", "profile_get", {})
    assert foreign.success is True
    assert foreign.result["profile"]["display_name"] == "bob"

    restarted, _ = build(tmp_path)
    persisted = invoke(
        restarted, principal(tmp_path), "personal", "profile_get", {}
    )
    assert persisted.result["profile"]["display_name"] == "Alice"


def test_goal_lifecycle_is_owner_bound_and_durable(gated, tmp_path):
    service, store, client = gated
    created = client.post(
        "/api/v1/platform/goals",
        json={
            "description": "Prepare research report",
            "desired_outcome": "Report written and reviewed",
            "acceptance_criteria": ["has citations"],
            "milestones": ["collect sources"],
            "budget_usd": 5,
        },
    )
    assert created.status_code == 200
    goal_id = created.json()["goal"]["goal_id"]

    listed = client.get("/api/v1/platform/goals").json()
    assert [item["goal_id"] for item in listed["goals"]] == [goal_id]

    progress = client.patch(
        f"/api/v1/platform/goals/{goal_id}",
        json={"status": "in_progress", "progress": 0.4},
    )
    assert progress.status_code == 200
    assert progress.json()["goal"]["progress"] == pytest.approx(0.4)

    events = client.get(f"/api/v1/platform/goals/{goal_id}").json()["events"]
    assert [item["event"] for item in events] == ["goal_created", "goal_updated"]

    foreign = invoke(
        service,
        principal(tmp_path, name="mallory"),
        "personal",
        "goal_get",
        {"goal_id": goal_id},
    )
    assert foreign.success is False
    assert foreign.status.value == "not_found"

    restarted, _ = build(tmp_path)
    durable = invoke(
        restarted,
        principal(tmp_path),
        "personal",
        "goal_get",
        {"goal_id": goal_id},
    )
    assert durable.result["goal"]["status"] == "in_progress"


def test_goal_completion_requires_approval(gated):
    service, store, client = gated
    created = client.post(
        "/api/v1/platform/goals", json={"description": "Finish task"}
    ).json()["goal"]
    goal_id = created["goal_id"]
    pending = client.patch(
        f"/api/v1/platform/goals/{goal_id}", json={"status": "completed"}
    )
    assert pending.status_code == 403
    assert pending.json()["detail"]["requires_approval"] is True
    approval_id = pending.json()["detail"]["approval_id"]
    service.approvals.approve(approval_id)
    done = client.patch(
        f"/api/v1/platform/goals/{goal_id}",
        json={"status": "completed"},
        params={"approval_id": approval_id},
    )
    assert done.status_code == 200
    assert done.json()["goal"]["status"] == "completed"


def test_local_computer_inspect_is_read_only_and_safe(gated, monkeypatch):
    monkeypatch.setenv("SUPER_SECRET_TOKEN", "must-not-appear")
    service, store, client = gated
    result = client.post("/api/v1/platform/computer/inspect")
    assert result.status_code == 200
    payload = result.json()["result"]
    assert payload["os_family"] in {"windows", "linux", "darwin"}
    
    assert "SUPER_SECRET_TOKEN" not in result.text
    assert "must-not-appear" not in result.text
    assert "workspace_root" not in payload
    evidence = result.json()["evidence"]
    assert evidence["environment_exposed"] is False
    assert evidence["result_digest"]
    assert evidence["filesystem_read"] is False
    receipt = result.json()["invocation_receipt"]
    assert receipt["action_type"] == "computer"
    assert receipt["action_name"] == "inspect"

