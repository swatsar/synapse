"""Checkpoint restore goes through the invocation gate."""

from __future__ import annotations

import uuid

import pytest

from synapse.api.checkpoint_actions import register_checkpoint_actions
from synapse.api.invocation_service import InvocationService
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import (
    ApprovalReference,
    InvocationRequest,
    InvocationStatus,
    Principal,
)
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager

pytestmark = pytest.mark.unit


class _Manager:
    def __init__(self, state=None):
        self.state = state
        self.calls = []

    def restore(self, checkpoint_id):
        self.calls.append(checkpoint_id)
        return self.state


def _build(tmp_path, manager):
    caps = ("system:restore",)
    capability_manager = CapabilityManager()
    for cap in caps:
        capability_manager.grant(cap)
    service = InvocationService(
        capability_manager=capability_manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(WorkspaceStore(tmp_path / "workspace.sqlite3")),
        checkpoint_manager=manager,
    )
    register_checkpoint_actions(service)
    principal = Principal(
        principal_id="operator-test",
        capabilities=caps,
        workspace_root=tmp_path,
    )
    return service, principal


@pytest.mark.asyncio
async def test_checkpoint_restore_requires_approval_and_replays_idempotently(tmp_path):
    checkpoint_id = str(uuid.uuid4())
    manager = _Manager({"value": 1})
    service, principal = _build(tmp_path, manager)

    request = InvocationRequest(
        principal=principal,
        action_type="checkpoint",
        action_name="restore",
        params={"checkpoint_id": checkpoint_id},
        idempotency_key="restore-1",
    )
    pending = await service.invoke(request)
    assert pending.status is InvocationStatus.APPROVAL_REQUIRED
    assert manager.calls == []
    approval_id = pending.result["approval_id"]
    service.approvals.approve(approval_id)

    executed = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="checkpoint",
            action_name="restore",
            params={"checkpoint_id": checkpoint_id},
            idempotency_key="restore-1",
            approval=ApprovalReference(approval_id, pending.result["fingerprint"]),
        )
    )
    assert executed.success is True
    assert executed.result["state"] == {"value": 1}
    assert manager.calls == [uuid.UUID(checkpoint_id)]

    replay = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="checkpoint",
            action_name="restore",
            params={"checkpoint_id": checkpoint_id},
            idempotency_key="restore-1",
        )
    )
    assert replay.success is True and replay.duplicate is True
    assert len(manager.calls) == 1


@pytest.mark.asyncio
async def test_checkpoint_restore_missing_checkpoint_reports_not_found(tmp_path):
    checkpoint_id = str(uuid.uuid4())
    manager = _Manager(None)
    service, principal = _build(tmp_path, manager)
    pending = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="checkpoint",
            action_name="restore",
            params={"checkpoint_id": checkpoint_id},
        )
    )
    approval_id = pending.result["approval_id"]
    service.approvals.approve(approval_id)
    missing = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="checkpoint",
            action_name="restore",
            params={"checkpoint_id": checkpoint_id},
            idempotency_key="restore-missing",
            approval=ApprovalReference(approval_id, pending.result["fingerprint"]),
        )
    )
    assert missing.status is InvocationStatus.NOT_FOUND
    assert missing.success is False
    assert manager.calls == [uuid.UUID(checkpoint_id)]
