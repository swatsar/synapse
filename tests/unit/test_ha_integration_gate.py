"""HA and integration control-plane mutations must go through InvocationService."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from synapse.api.ha_actions import register_ha_actions
from synapse.api.integration_actions import register_integration_actions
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

ALL_CAPS = ("routing:write", "integrations:write")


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
    register_ha_actions(service)
    register_integration_actions(service)
    principal = Principal(
        principal_id="operator-test",
        capabilities=caps,
        workspace_root=tmp_path,
    )
    return service, principal, workspace_store


def _request(principal, action_type, action_name, params, *, key=None, approval=None):
    return InvocationRequest(
        principal=principal,
        action_type=action_type,
        action_name=action_name,
        params=params,
        idempotency_key=key,
        approval=approval,
        workspace_id=str(principal.workspace_root),
    )


@pytest.mark.asyncio
async def test_ha_drain_requires_approval_and_changes_node_state_only_after(tmp_path, monkeypatch):
    import synapse.ha.failover as failover

    manager = failover.HaManager()
    node = failover.HaNode(node_id="n1")
    manager.register(node)
    monkeypatch.setattr(failover, "_HA", manager)
    service, principal, _ = _service(tmp_path)

    pending = await service.invoke(_request(principal, "ha", "drain", {"node_id": "n1"}))
    assert pending.status is InvocationStatus.APPROVAL_REQUIRED
    assert pending.success is False
    assert node.draining is False
    approval_id = pending.result["approval_id"]
    assert service.approvals.approve(approval_id) is not None

    executed = await service.invoke(
        _request(
            principal,
            "ha",
            "drain",
            {"node_id": "n1"},
            key="ha-drain-1",
            approval=ApprovalReference(approval_id, pending.result["fingerprint"]),
        )
    )
    assert executed.success is True
    assert node.draining is True
    assert executed.receipt["action_type"] == "ha"
    assert executed.receipt["action_name"] == "drain"


@pytest.mark.asyncio
async def test_executor_write_mode_requires_approval_and_read_only_update_does_not(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    service, principal, _ = _service(tmp_path)

    read_only = await service.invoke(
        _request(
            principal,
            "integrations",
            "update_executor",
            {"executor_id": "codex", "changes": {"enabled": True}},
        )
    )
    assert read_only.success is True
    config_path = tmp_path / ".synapse" / "integrations" / "executors.json"
    assert json.loads(config_path.read_text(encoding="utf-8"))["codex"]["enabled"] is True

    pending = await service.invoke(
        _request(
            principal,
            "integrations",
            "update_executor_write",
            {"executor_id": "codex", "changes": {"write_enabled": True}},
        )
    )
    assert pending.status is InvocationStatus.APPROVAL_REQUIRED
    assert not json.loads(config_path.read_text(encoding="utf-8"))["codex"].get("write_enabled")
    approval_id = pending.result["approval_id"]
    assert service.approvals.approve(approval_id) is not None
    executed = await service.invoke(
        _request(
            principal,
            "integrations",
            "update_executor_write",
            {"executor_id": "codex", "changes": {"write_enabled": True}},
            key="executor-write-1",
            approval=ApprovalReference(approval_id, pending.result["fingerprint"]),
        )
    )
    assert executed.success is True
    assert json.loads(config_path.read_text(encoding="utf-8"))["codex"]["write_enabled"] is True


@pytest.mark.asyncio
async def test_mcp_secret_payload_is_rejected_after_approval_without_persisting(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    service, principal, _ = _service(tmp_path)
    params = {
        "server_id": "srv",
        "payload": {
            "id": "srv",
            "transport": "streamable_http",
            "url": "https://example.test/mcp?api_key=do-not-store",
        },
    }
    pending = await service.invoke(_request(principal, "integrations", "upsert_mcp", params))
    assert pending.status is InvocationStatus.APPROVAL_REQUIRED
    approval_id = pending.result["approval_id"]
    service.approvals.approve(approval_id)
    failed = await service.invoke(
        _request(
            principal,
            "integrations",
            "upsert_mcp",
            params,
            key="mcp-secret-1",
            approval=ApprovalReference(approval_id, pending.result["fingerprint"]),
        )
    )
    assert failed.success is False
    assert failed.status is InvocationStatus.FAILED
    assert "secret" in (failed.error or "").lower()
    assert not (tmp_path / ".synapse" / "integrations" / "mcp_servers.json").exists()


@pytest.mark.asyncio
async def test_sync_agents_reports_conflict_without_clis_and_succeeds_with_cli(
    tmp_path, monkeypatch
):
    import synapse.integrations.external_agents as external_agents

    service, principal, _ = _service(tmp_path)
    monkeypatch.setattr(external_agents, "sync_agents_to_control_plane", lambda: [])
    conflict = await service.invoke(_request(principal, "integrations", "sync_agents", {}))
    assert conflict.success is False
    assert conflict.status is InvocationStatus.CONFLICT

    monkeypatch.setattr(
        external_agents,
        "sync_agents_to_control_plane",
        lambda: [{"id": "codex", "argv": ["codex"], "version": None}],
    )
    ok = await service.invoke(_request(principal, "integrations", "sync_agents", {}))
    assert ok.success is True
    assert ok.result["synced"] == [{"id": "codex", "argv": ["codex"], "version": None}]
