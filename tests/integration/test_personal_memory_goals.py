"""Unified personal memory and real goal-to-task execution."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import _validate_milestone_dag, register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import InvocationRequest, Principal
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES
from synapse.work.engine import WorkEngine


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
    service.work_engine = WorkEngine(tmp_path / "work.sqlite3")
    register_platform_actions(service)
    return service, store, manager


def principal(tmp_path, name="api-operator"):
    return Principal(
        principal_id=name,
        tenant_id="local",
        capabilities=DEFAULT_OPERATOR_CAPABILITIES,
        workspace_root=tmp_path,
    )


def invoke(service, principal_, action, params, key=None):
    return asyncio.run(
        service.invoke(
            InvocationRequest(
                principal=principal_,
                action_type="personal",
                action_name=action,
                params=params,
                idempotency_key=key,
            )
        )
    )


@pytest.fixture
def gated(tmp_path, monkeypatch):
    service, store, manager = build(tmp_path)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service", lambda: service
    )
    monkeypatch.setattr(app.state, "container", None, raising=False)
    monkeypatch.setattr(app.state, "invocation_service", service, raising=False)
    return service, store, manager, TestClient(app)


def test_personal_memory_provenance_search_and_owner_isolation(gated, tmp_path):
    service, store, manager, client = gated
    created = client.post(
        "/api/v1/platform/personal-memory",
        json={
            "content": "Предпочитаю короткие ответы на русском языке",
            "provenance": "user_explicit",
            "memory_type": "user_profile",
        },
    )
    assert created.status_code == 200
    memory_id = created.json()["memory"]["memory_id"]

    inferred = client.post(
        "/api/v1/platform/personal-memory",
        json={
            "content": "возможно пользователь любит короткие ответы",
            "provenance": "agent_inferred",
        },
    ).json()["memory"]["memory_id"]

    results = client.post(
        "/api/v1/platform/personal-memory/search",
        params={"query": "короткие ответы"},
    ).json()["memories"]
    assert [item["memory_id"] for item in results][:2] == [memory_id, inferred]

    foreign = invoke(service, principal(tmp_path, name="mallory"), "memory_get", {"memory_id": memory_id})
    assert foreign.success is False and foreign.status.value == "not_found"

    updated = client.patch(
        f"/api/v1/platform/personal-memory/{memory_id}",
        json={"content": "Предпочитаю развёрнутые ответы на русском"},
    ).json()["memory"]
    assert updated["revision"] == 2
    assert store.get_personal_memory(memory_id) is None  # superseded by tombstone

    assert client.delete(f"/api/v1/platform/personal-memory/{updated['memory_id']}").status_code == 200
    assert client.get(f"/api/v1/platform/personal-memory/{updated['memory_id']}").status_code == 404


def test_memory_export_has_version_and_no_secrets(gated, monkeypatch):
    service, store, manager, client = gated
    monkeypatch.setenv("SECRET_FOR_MEMORY_TEST", "must-not-leak")
    client.post(
        "/api/v1/platform/personal-memory",
        json={"content": "my project uses local models", "provenance": "user_explicit"},
    )
    exported = client.get("/api/v1/platform/personal-memory/export").json()["export"]
    assert exported["schema_version"] == "1.0"
    assert exported["count"] == 1
    assert "must-not-leak" not in str(exported)


def test_milestone_dag_validation_rejects_bad_graphs():
    _, error = _validate_milestone_dag([
        {"id": "a", "depends_on": ["missing"]},
    ])
    assert "missing dependency" in error
    _, error = _validate_milestone_dag([
        {"id": "a", "depends_on": ["b"]},
        {"id": "b", "depends_on": ["a"]},
    ])
    assert "cycle" in error
    _, error = _validate_milestone_dag([{"id": "a"}, {"id": "a"}])
    assert "duplicate" in error


def test_goal_runs_real_computer_inspect_and_persists_evidence(gated, tmp_path):
    service, store, manager, client = gated
    created = client.post(
        "/api/v1/platform/goals",
        json={
            "description": "Проверять состояние компьютера",
            "desired_outcome": "Получить безопасную диагностику",
            "acceptance_criteria": ["evidence present"],
            "milestones": [{"id": "inspect", "action": "computer/inspect", "depends_on": []}],
        },
    ).json()["goal"]
    goal_id = created["goal_id"]

    executed = client.post(f"/api/v1/platform/goals/{goal_id}/run", params={"timeout_seconds": 10})
    assert executed.status_code == 200, executed.text
    payload = executed.json()
    assert payload["execution"]["result"]["result"]["os_family"]
    goal = payload["goal"]
    assert goal["status"] == "completed"
    assert goal["progress"] == 1.0
    evidence = goal["evidence"][0]
    assert evidence["milestone_id"] == "inspect"
    assert evidence["verification"]["decision"] == "confirmed_success"
    assert evidence["receipt"]["invocation_id"]

    # Re-running a completed goal does not create a second external action.
    second = client.post(f"/api/v1/platform/goals/{goal_id}/run", params={"timeout_seconds": 5})
    assert second.status_code == 409

    restarted, restarted_store, _ = build(tmp_path)
    persisted = invoke(restarted, principal(tmp_path), "goal_get", {"goal_id": goal_id})
    assert persisted.result["goal"]["status"] == "completed"
    assert len(persisted.result["goal"]["evidence"]) == 1


def test_goal_execution_requires_capability(gated, tmp_path):
    service, store, manager, client = gated
    goal_id = client.post(
        "/api/v1/platform/goals",
        json={
            "description": "read-only check",
            "milestones": [{"id": "inspect", "action": "computer/inspect"}],
        },
    ).json()["goal"]["goal_id"]
    manager.revoke("computer:inspect")
    denied = client.post(f"/api/v1/platform/goals/{goal_id}/run", params={"timeout_seconds": 5})
    assert denied.status_code == 403
    goal = client.get(f"/api/v1/platform/goals/{goal_id}").json()["goal"]
    assert goal["evidence"] == []
