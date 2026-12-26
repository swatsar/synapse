"""Development and teaching actions must only execute through InvocationService."""

from __future__ import annotations

from pathlib import Path

import pytest

from synapse.api.development_teaching_actions import register_development_teaching_actions
from synapse.api.invocation_service import InvocationService
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import InvocationRequest, InvocationStatus, Principal
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.development import DevelopmentVectorStore
from synapse.learning.sessions import TeachingSessionStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager

pytestmark = pytest.mark.unit

ALL_CAPS = ("goal:read", "goal:manage", "profile:write", "memory:write")


def _service(tmp_path: Path, caps: tuple[str, ...] = ALL_CAPS):
    manager = CapabilityManager()
    for capability in caps:
        manager.grant(capability)
    workspace_store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(workspace_store),
    )
    register_development_teaching_actions(service)
    principal = Principal(
        principal_id="operator-test",
        capabilities=caps,
        workspace_root=tmp_path,
    )
    return service, principal, workspace_store


def _request(principal, action_type, action_name, params, *, key=None):
    return InvocationRequest(
        principal=principal,
        action_type=action_type,
        action_name=action_name,
        params=params,
        idempotency_key=key,
        workspace_id=str(principal.workspace_root),
    )


def test_pillar_manifests_use_least_existing_capabilities(tmp_path):
    service, _, _ = _service(tmp_path)
    expected = {
        ("development", "upsert_vector"): ("profile:write", 2),
        ("development", "add_goal"): ("goal:manage", 2),
        ("development", "cancel_goal"): ("goal:manage", 2),
        ("development", "detect_gaps"): ("goal:read", 1),
        ("teaching", "create_session"): ("memory:write", 2),
        ("teaching", "add_question"): ("memory:write", 2),
        ("teaching", "add_explanation"): ("memory:write", 2),
        ("teaching", "examine"): ("memory:write", 2),
        ("teaching", "complete"): ("memory:write", 2),
    }
    for (action_type, action_name), (capability, risk) in expected.items():
        manifest = service.manifest(action_type, action_name)
        assert manifest is not None
        assert manifest.required_capabilities == (capability,)
        assert manifest.risk_level == risk
        assert manifest.requires_approval is False


@pytest.mark.asyncio
async def test_development_goal_capability_denial_never_mutates_store(tmp_path):
    service, principal, _ = _service(tmp_path, caps=("goal:read",))
    result = await service.invoke(
        _request(
            principal,
            "development",
            "add_goal",
            {"owner_id": "u1", "statement": "learn fractions", "priority": 0.9},
        )
    )
    assert result.status is InvocationStatus.DENIED
    assert result.success is False
    store = DevelopmentVectorStore(tmp_path / ".synapse" / "development.sqlite3")
    try:
        assert store.list_vectors() == []
    finally:
        store.close()


@pytest.mark.asyncio
async def test_development_goal_success_is_idempotent_and_audited(tmp_path):
    service, principal, _ = _service(tmp_path)
    params = {"owner_id": "u1", "statement": "debug cancellation", "priority": 0.8}
    first = await service.invoke(
        _request(principal, "development", "add_goal", params, key="goal-1")
    )
    assert first.success is True
    assert first.status is InvocationStatus.SUCCESS
    assert first.receipt["invocation_id"] == first.invocation_id
    assert first.result["goal"]["statement"] == "debug cancellation"
    second = await service.invoke(
        _request(principal, "development", "add_goal", params, key="goal-1")
    )
    assert second.success is True
    assert second.duplicate is True
    store = DevelopmentVectorStore(tmp_path / ".synapse" / "development.sqlite3")
    try:
        vector = store.get_latest_for_owner("u1", str(tmp_path.resolve()))
        assert vector is not None
        assert len(vector.goals) == 1
    finally:
        store.close()


@pytest.mark.asyncio
async def test_development_cancel_missing_goal_reports_not_found(tmp_path):
    service, principal, _ = _service(tmp_path)
    result = await service.invoke(
        _request(
            principal,
            "development",
            "cancel_goal",
            {"owner_id": "u1", "goal_id": "missing"},
        )
    )
    assert result.status is InvocationStatus.NOT_FOUND
    assert result.success is False


@pytest.mark.asyncio
async def test_teaching_flow_executes_only_through_gate_with_receipts(tmp_path):
    service, principal, _ = _service(tmp_path)
    created = await service.invoke(
        _request(
            principal,
            "teaching",
            "create_session",
            {"target_capability": "fractions", "training_usage_rights": "none"},
        )
    )
    assert created.success is True
    assert created.receipt["action_type"] == "teaching"
    assert created.receipt["action_name"] == "create_session"
    session_id = created.result["session"]["session_id"]

    question = await service.invoke(
        _request(
            principal,
            "teaching",
            "add_question",
            {"session_id": session_id, "question": "why?", "author": "student"},
        )
    )
    assert question.success is True

    examined = await service.invoke(
        _request(
            principal,
            "teaching",
            "examine",
            {
                "session_id": session_id,
                "holdout_results": [{"task": "unseen", "passed": True}] * 3,
                "baseline": 0.5,
            },
        )
    )
    assert examined.success is True
    assert examined.result["examination"]["passed"] is False

    completed = await service.invoke(
        _request(principal, "teaching", "complete", {"session_id": session_id})
    )
    assert completed.success is True
    assert completed.result["session"]["completion_status"] == "completed"

    store = TeachingSessionStore(tmp_path / ".synapse" / "teaching.sqlite3")
    try:
        session = store.get(session_id)
        assert session is not None
        assert session.student_questions
        assert session.independent_examination is not None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_teaching_session_denied_without_memory_write(tmp_path):
    service, principal, _ = _service(tmp_path, caps=("goal:read",))
    result = await service.invoke(
        _request(principal, "teaching", "create_session", {"target_capability": "x"})
    )
    assert result.status is InvocationStatus.DENIED
    store = TeachingSessionStore(tmp_path / ".synapse" / "teaching.sqlite3")
    try:
        assert store.list_sessions() == []
    finally:
        store.close()
