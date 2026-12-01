"""Gated project analysis: real files -> grounded memory + durable goal."""
from __future__ import annotations

import asyncio
from pathlib import Path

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

pytestmark = pytest.mark.integration


def build(tmp_path: Path, capabilities=DEFAULT_OPERATOR_CAPABILITIES):
    manager = CapabilityManager()
    for capability in capabilities:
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


def principal(tmp_path: Path, capabilities=DEFAULT_OPERATOR_CAPABILITIES):
    return Principal(
        principal_id="api-operator",
        tenant_id="local",
        capabilities=capabilities,
        workspace_root=tmp_path,
    )


def make_project(workspace: Path, name: str = "demo") -> Path:
    target = workspace / name
    (target / "src").mkdir(parents=True)
    (target / "tests").mkdir()
    (target / "README.md").write_text("# Demo\n", encoding="utf-8")
    (target / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (target / "src" / "main.py").write_text("# TODO: implement\nvalue = 1\n", encoding="utf-8")
    (target / "tests" / "test_main.py").write_text("def test_value():\n    pass\n", encoding="utf-8")
    return target


def invoke(service, principal_, target, key, scope=None, workspace=None):
    return asyncio.run(
        service.invoke(
            InvocationRequest(
                principal=principal_,
                action_type="project",
                action_name="analyze",
                params={"target_dir": str(target)},
                idempotency_key=key,
                resource_scope=scope if scope is not None else (str(target),),
                workspace_id=str(workspace or target),
            )
        )
    )


def test_analyze_persists_grounded_memory_and_goal(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = make_project(workspace)
    service, store = build(workspace)
    result = invoke(service, principal(workspace), target, "analyze-1", workspace=workspace)

    assert result.success, result.error
    body = result.result
    assert body["summary"]["file_count"] == 4
    assert "TODO" in body["summary"]["text"]
    assert {"structure", "tests"} <= {m["id"] for m in store.get_personal_goal(
        body["goal"]["goal_id"], "local:api-operator"
    )["milestones"]}
    assert result.receipt["action_type"] == "project"
    assert body["memory"]["success"] and body["goal"]["success"]

    memory_id = body["memory"]["memory_id"]
    memory = store.get_personal_memory(memory_id)
    assert memory is not None
    assert memory["provenance"] == "tool_observed"
    assert memory["source_identity"] == "project/analyze"
    assert memory["confidence"] == body["summary"]["analysis_confidence"] < 1.0
    assert "Файлов: 4" in memory["content"]

    goal_id = body["goal"]["goal_id"]
    assert any(
        event["event"] == "goal_created"
        for event in store.personal_goal_events(goal_id)
    )


def test_replay_never_duplicates_goal_or_memory(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = make_project(workspace)
    service, store = build(workspace)
    first = invoke(service, principal(workspace), target, "same-key", workspace=workspace)
    second = invoke(service, principal(workspace), target, "same-key", workspace=workspace)

    assert first.success and second.duplicate
    assert first.result["goal"]["goal_id"] == second.result["goal"]["goal_id"]
    assert first.result["memory"]["memory_id"] == second.result["memory"]["memory_id"]
    assert len(store.list_personal_goals("local:api-operator")) == 1
    assert len(store.list_personal_memories("local:api-operator")) == 1


def test_without_fs_read_the_handler_never_runs(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = make_project(workspace)
    caps = tuple(cap for cap in DEFAULT_OPERATOR_CAPABILITIES if cap != "fs:read")
    service, store = build(workspace, caps)
    result = invoke(service, principal(workspace, caps), target, "no-fs", workspace=workspace)

    assert not result.success
    assert result.status.value == "denied"
    assert store.list_personal_goals("local:api-operator") == []
    assert store.list_personal_memories("local:api-operator") == []


def test_target_outside_allowed_workspace_is_denied(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    private = tmp_path / "private"
    make_project(private)
    service, store = build(workspace)
    result = invoke(
        service, principal(workspace), private, "escape",
        scope=(str(private),), workspace=workspace,
    )
    assert not result.success
    assert result.status.value == "denied"
    assert store.list_personal_goals("local:api-operator") == []


def test_http_route_uses_the_real_gate(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = make_project(workspace)
    service, store = build(workspace)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service", lambda: service
    )
    app.state.rate_limiter.reset()
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/platform/project/analyze",
            json={"target_dir": str(target)},
            headers={"Idempotency-Key": "http-1"},
        )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["summary"]["file_count"] == 4
    assert payload["invocation_receipt"]["action_type"] == "project"
    assert len(store.list_personal_goals("local:api-operator")) == 1

    history = client.get("/api/v1/platform/project/analyses")
    assert history.status_code == 200
    rows = history.json()["analyses"]
    assert len(rows) == 1
    assert rows[0]["status"] == "complete"
    assert rows[0]["goal_id"] == payload["goal"]["goal_id"]
