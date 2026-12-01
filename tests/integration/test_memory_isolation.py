"""D2: memory mutations are tenant/workspace scoped and idempotent."""

from __future__ import annotations

from pathlib import Path

import pytest

from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import (
    ActionManifest,
    InvocationRequest,
    Principal,
    action_fingerprint,
)
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.memory.vault import MemoryVault
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager


def build(tmp_path: Path):
    manager = CapabilityManager()
    manager.grant("memory:write")
    store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
    )
    register_platform_actions(service)
    return service


def principal(tenant: str, workspace: Path, caps=("memory:write",)):
    return Principal(
        principal_id=f"operator-{tenant}",
        capabilities=caps,
        workspace_root=workspace,
        tenant_id=tenant,
    )


def req(p, action, params, key=None):
    return InvocationRequest(
        principal=p,
        action_type="memory",
        action_name=action,
        params=params,
        idempotency_key=key,
    )


@pytest.fixture
def vault(tmp_path, monkeypatch):
    isolated = MemoryVault(tmp_path / "vault.json")
    monkeypatch.setattr("synapse.memory.vault._default_vault", isolated)
    return isolated


@pytest.mark.asyncio
async def test_cross_tenant_list_and_delete_are_blocked(tmp_path, vault):
    service = build(tmp_path)
    alice_ws = tmp_path / "alice"
    bob_ws = tmp_path / "bob"
    alice = principal("tenant-a", alice_ws)
    bob = principal("tenant-b", bob_ws)

    created = await service.invoke(
        req(alice, "create", {"title": "Private", "content": "tenant-a only"})
    )
    assert created.success is True
    entry_id = created.result["created"]["id"]
    assert created.result["created"]["tenant_id"] == "tenant-a"
    assert created.result["created"]["workspace_id"] == str(alice_ws)

    same_tenant_other_ws = principal("tenant-a", bob_ws)
    assert vault.list_entries(tenant_id="tenant-a", workspace_id=str(bob_ws)) == []
    assert vault.get_entry(entry_id, "tenant-a", str(bob_ws)) is None

    foreign_delete = await service.invoke(req(bob, "delete", {"entry_id": entry_id}))
    assert foreign_delete.success is False
    assert foreign_delete.result["status"] == "not_found"
    assert vault.get_entry(entry_id) is not None  # no mutation

    own_delete = await service.invoke(req(alice, "delete", {"entry_id": entry_id}))
    assert own_delete.success is True
    assert vault.get_entry(entry_id) is None


@pytest.mark.asyncio
async def test_create_replay_is_local_and_does_not_duplicate(tmp_path, vault):
    service = build(tmp_path)
    owner = principal("tenant-a", tmp_path)
    params = {"title": "Idempotent", "content": "only once"}

    first = await service.invoke(req(owner, "create", params, key="mem-key"))
    replay = await service.invoke(req(owner, "create", params, key="mem-key"))

    assert first.success is True and replay.success is True
    assert replay.duplicate is True
    assert len(vault.list_entries(tenant_id="tenant-a", workspace_id=str(tmp_path))) == 1


@pytest.mark.asyncio
async def test_same_key_with_different_parameters_conflicts(tmp_path, vault):
    service = build(tmp_path)
    owner = principal("tenant-a", tmp_path)

    await service.invoke(
        req(owner, "create", {"title": "One", "content": "one"}, key="reuse")
    )
    second = await service.invoke(
        req(owner, "create", {"title": "Two", "content": "two"}, key="reuse")
    )

    assert second.status.value == "conflict"
    assert len(vault.list_entries(tenant_id="tenant-a", workspace_id=str(tmp_path))) == 1


@pytest.mark.asyncio
async def test_storage_failure_is_reported_without_success(tmp_path, vault, monkeypatch):
    service = build(tmp_path)
    owner = principal("tenant-a", tmp_path)
    monkeypatch.setattr(vault, "_save", lambda: False)

    result = await service.invoke(
        req(owner, "create", {"title": "Will fail", "content": "disk issue"})
    )

    assert result.success is False
    assert result.status.value == "failed"
    assert "storage failed" in (result.error or "")
    assert vault.list_entries(tenant_id="tenant-a", workspace_id=str(tmp_path)) == []


@pytest.mark.asyncio
async def test_missing_capability_denies_memory_writes(tmp_path, vault):
    service = build(tmp_path)
    unprivileged = principal("tenant-a", tmp_path, caps=())

    result = await service.invoke(
        req(unprivileged, "create", {"title": "No", "content": "denied"})
    )

    assert result.status.value == "denied"
    assert vault.list_entries(tenant_id="tenant-a", workspace_id=str(tmp_path)) == []
