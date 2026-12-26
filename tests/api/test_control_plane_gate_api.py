"""HTTP regression for gated HA and integration control-plane mutations."""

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
    import synapse.api.routes.tools_platform as tools_platform

    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    manager = CapabilityManager()
    for capability in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(capability)
    workspace_store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(workspace_store),
    )
    register_platform_actions(service)
    monkeypatch.setattr("synapse.api.invocation_service.get_invocation_service", lambda: service)
    monkeypatch.setattr(tools_platform, "get_invocation_service", lambda: service)
    return TestClient(app), service


def test_ha_drain_http_requires_approval_then_succeeds(tmp_path, monkeypatch):
    import synapse.ha.failover as failover

    manager = failover.HaManager()
    manager.register(failover.HaNode(node_id="n1"))
    monkeypatch.setattr(failover, "_HA", manager)
    client, service = _client(tmp_path, monkeypatch)

    pending = client.post("/api/v1/ha/drain/n1")
    assert pending.status_code == 403
    detail = pending.json()["detail"]
    assert detail["status"] == "approval_required"
    assert manager._nodes["n1"].draining is False
    assert service.approvals.approve(detail["approval_id"]) is not None

    done = client.post(
        "/api/v1/ha/drain/n1",
        params={"approval_id": detail["approval_id"]},
        headers={"Idempotency-Key": "ha-drain-http-1"},
    )
    assert done.status_code == 200, done.text
    assert manager._nodes["n1"].draining is True
    assert done.json()["invocation_receipt"]["action_type"] == "ha"


def test_executor_write_http_requires_approval_but_read_only_enable_does_not(tmp_path, monkeypatch):
    client, service = _client(tmp_path, monkeypatch)

    read_only = client.patch("/api/v1/integrations/executors/codex", json={"enabled": True})
    assert read_only.status_code == 200, read_only.text
    assert read_only.json()["config"]["enabled"] is True

    pending = client.patch("/api/v1/integrations/executors/codex", json={"write_enabled": True})
    assert pending.status_code == 403
    detail = pending.json()["detail"]
    assert detail["status"] == "approval_required"
    assert service.approvals.approve(detail["approval_id"]) is not None
    approved = client.patch(
        "/api/v1/integrations/executors/codex",
        params={"approval_id": detail["approval_id"]},
        headers={"Idempotency-Key": "executor-write-http-1"},
        json={"write_enabled": True},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["config"]["write_enabled"] is True


def test_checkpoint_restore_http_requires_approval(tmp_path, monkeypatch):
    import uuid

    client, service = _client(tmp_path, monkeypatch)

    class _Manager:
        def restore(self, checkpoint_id):
            return {"checkpoint": str(checkpoint_id)}

    service.checkpoint_manager = _Manager()
    checkpoint_id = str(uuid.uuid4())
    pending = client.post(f"/api/v1/checkpoints/{checkpoint_id}/restore")
    assert pending.status_code == 403
    detail = pending.json()["detail"]
    assert detail["status"] == "approval_required"
    assert service.approvals.approve(detail["approval_id"]) is not None
    restored = client.post(
        f"/api/v1/checkpoints/{checkpoint_id}/restore",
        params={"approval_id": detail["approval_id"]},
        headers={"Idempotency-Key": "checkpoint-restore-1"},
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["state"] == {"checkpoint": checkpoint_id}
    assert restored.json()["invocation_receipt"]["action_type"] == "checkpoint"
