"""Durable project workflow: partial failures, restart and goal execution."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import (
    InvocationRequest,
    InvocationResult,
    InvocationStatus,
    Principal,
)
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

pytestmark = pytest.mark.integration

OWNER = "local:api-operator"


def build(workspace: Path):
    manager = CapabilityManager()
    for cap in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(cap)
    store = WorkspaceStore(workspace / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=workspace,
        store=SqliteInvocationStore(workspace / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
    )
    register_platform_actions(service)
    return service, store, manager


def principal(workspace: Path):
    return Principal(
        principal_id="api-operator", tenant_id="local",
        capabilities=DEFAULT_OPERATOR_CAPABILITIES, workspace_root=workspace,
    )


def make_project(workspace: Path) -> Path:
    target = workspace / "demo"
    (target / "src").mkdir(parents=True)
    (target / "tests").mkdir()
    (target / "README.md").write_text("# Demo\n", encoding="utf-8")
    (target / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (target / "src" / "main.py").write_text("# TODO\nvalue = 1\n", encoding="utf-8")
    (target / "tests" / "test_main.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    return target


async def analyze(service, workspace, target, key):
    return await service.invoke(InvocationRequest(
        principal=principal(workspace), action_type="project", action_name="analyze",
        params={"target_dir": str(target)}, idempotency_key=key,
        resource_scope=(str(target),), workspace_id=str(workspace),
    ))


def fail_nested(service, action_name: str, *, revoke=None, manager=None):
    original = service.invoke

    async def patched(request, **kwargs):
        if request.action_name == action_name:
            if revoke is not None and manager is not None:
                manager.revoke(revoke)
            return InvocationResult(
                invocation_id="injected", status=InvocationStatus.FAILED,
                success=False, action_type=request.action_type,
                action_name=request.action_name, error=f"injected_{action_name}_failure",
            )
        return await original(request, **kwargs)

    service.invoke = patched
    return original


def test_memory_failure_is_resumable_without_duplicates(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = make_project(workspace)
    service, store, manager = build(workspace)
    original = fail_nested(service, "memory_create")
    first = asyncio.run(analyze(service, workspace, target, "fail-memory"))
    assert first.status.value == "failed"
    assert first.result["status"] == "reconciliation_required"
    assert first.result["failed_step"] == "memory"
    assert store.list_project_analyses(OWNER)[0]["status"] == "memory_failed"
    assert store.list_personal_memories(OWNER) == []

    service.invoke = original  # restore original behaviour
    retry = asyncio.run(analyze(service, workspace, target, "retry-memory"))
    assert retry.success, retry.error
    assert len(store.list_personal_memories(OWNER)) == 1
    assert len(store.list_personal_goals(OWNER)) == 1
    assert store.list_project_analyses(OWNER)[0]["status"] == "complete"


def test_goal_failure_after_memory_is_resumable(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = make_project(workspace)
    service, store, manager = build(workspace)
    original = fail_nested(service, "goal_create")
    first = asyncio.run(analyze(service, workspace, target, "fail-goal"))
    assert first.result["failed_step"] == "goal"
    memory_id = first.result["memory_id"]
    assert store.get_personal_memory(memory_id) is not None
    assert store.list_personal_goals(OWNER) == []
    assert store.list_project_analyses(OWNER)[0]["status"] == "goal_failed"

    service.invoke = original
    retry = asyncio.run(analyze(service, workspace, target, "retry-goal"))
    assert retry.success
    assert retry.result["memory"]["memory_id"] == memory_id
    assert len(store.list_personal_memories(OWNER)) == 1
    assert len(store.list_personal_goals(OWNER)) == 1


def test_capability_revoked_between_nested_calls_gives_honest_partial(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = make_project(workspace)
    service, store, manager = build(workspace)
    fail_nested(service, "goal_create", revoke="goal:manage", manager=manager)
    result = asyncio.run(analyze(service, workspace, target, "revoked"))
    assert result.result["status"] == "reconciliation_required"
    assert store.get_personal_goal(
        store.list_project_analyses(OWNER)[0]["goal_id"] or "missing", OWNER
    ) is None
    assert len(store.list_personal_memories(OWNER)) == 1


def test_parallel_requests_do_not_duplicate_records(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = make_project(workspace)
    service, store, _ = build(workspace)

    async def both():
        return await asyncio.gather(
            analyze(service, workspace, target, "parallel-1"),
            analyze(service, workspace, target, "parallel-2"),
        )

    results = asyncio.run(both())
    assert all(item.success for item in results)
    assert len(store.list_personal_memories(OWNER)) == 1
    assert len(store.list_personal_goals(OWNER)) == 1
    assert len(store.list_project_analyses(OWNER)) == 1


def test_restart_keeps_completed_milestones_and_continues(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = make_project(workspace)
    service, store, _ = build(workspace)
    analysis = asyncio.run(analyze(service, workspace, target, "goal-run"))
    goal_id = analysis.result["goal"]["goal_id"]

    def run_next(current_service):
        return asyncio.run(current_service.invoke(InvocationRequest(
            principal=principal(workspace), action_type="personal", action_name="goal_run",
            params={"goal_id": goal_id}, workspace_id=str(workspace),
        )))

    first = run_next(service)
    assert first.success and first.result["milestone_id"] == "structure"
    assert first.result["execution"]["action_type"] == "project"
    evidence_before = len(store.get_personal_goal(goal_id, OWNER)["evidence"])

    # Simulate restart: new service and stores over the same durable database.
    service2, store2, _ = build(workspace)
    second = run_next(service2)
    assert second.success and second.result["milestone_id"] == "entry_points"
    goal = store2.get_personal_goal(goal_id, OWNER)
    assert len(goal["evidence"]) == evidence_before + 1
    assert goal["progress"] > 0
    assert any(
        event["verification"]["decision"] == "confirmed_success"
        for event in goal["evidence"]
    )


def test_changed_project_creates_a_new_snapshot_version(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = make_project(workspace)
    service, store, _ = build(workspace)
    first = asyncio.run(analyze(service, workspace, target, "v1"))
    (target / "src" / "main.py").write_text("# TODO\nvalue = 2\n", encoding="utf-8")
    second = asyncio.run(analyze(service, workspace, target, "v2"))

    assert second.success
    assert first.result["analysis_id"] != second.result["analysis_id"]
    assert second.result["previous_analysis_id"] == first.result["analysis_id"]
    assert "src/main.py" in second.result["changed_files"]["modified"]
    history = store.list_project_analyses(OWNER, str(target))
    assert len(history) == 2
    assert len(store.list_personal_memories(OWNER)) == 2
