"""State import/export now goes through the invocation gate."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.core.invocation import action_fingerprint
from synapse.replication import export_bundle
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager


def build(tmp_path, capabilities=("replication:import", "replication:export")):
    manager = CapabilityManager()
    for capability in capabilities:
        manager.grant(capability)
    store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path / "target",
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
    )
    service.workspace_root.mkdir(parents=True, exist_ok=True)
    register_platform_actions(service)
    return service, manager


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    replica_dir = tmp_path / "replicas"
    replica_dir.mkdir()
    monkeypatch.setenv("SYNAPSE_REPLICA_DIR", str(replica_dir))
    source = tmp_path / "source"
    source.mkdir()
    (source / ".synapse").mkdir()
    # Only the documented portable-state paths are included in a bundle.
    (source / ".synapse" / "memory_vault.json").write_text(
        '{"entries": []}', encoding="utf-8"
    )
    target = replica_dir / "replica_test.zip"
    return export_bundle(target, root=source)["bundle_sha256"], target


def client_for(monkeypatch, service):
    monkeypatch.setattr(
        "synapse.api.invocation_service.get_invocation_service", lambda: service
    )
    return TestClient(app)


def test_import_requires_approval_and_is_idempotent(tmp_path, bundle, monkeypatch):
    service, _ = build(tmp_path)
    client = client_for(monkeypatch, service)
    _, path = bundle
    body = {"path": str(path), "overwrite": False, "idempotency_key": "import-1"}

    pending = client.post("/api/v1/replication/import", json=body)
    assert pending.status_code == 403
    detail = pending.json()["detail"]
    assert detail["requires_approval"] is True
    assert detail["fingerprint"] == action_fingerprint("replica", "import", {
        "path": str(path), "overwrite": False
    })
    assert not (service.workspace_root / ".synapse" / "memory_vault.json").exists()

    service.approvals.approve(detail["approval_id"])
    imported = client.post(
        "/api/v1/replication/import",
        json={**body, "approval_id": detail["approval_id"]},
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["result"]["imported"] == [".synapse/memory_vault.json"]
    assert (
        service.workspace_root / ".synapse" / "memory_vault.json"
    ).read_text(encoding="utf-8") == '{"entries": []}'

    replay = client.post(
        "/api/v1/replication/import",
        json={**body, "approval_id": detail["approval_id"]},
    )
    assert replay.status_code == 200
    assert replay.json()["invocation_receipt"]["duplicate"] is True


def test_import_approval_cannot_be_reused_for_another_bundle(tmp_path, bundle, monkeypatch):
    service, _ = build(tmp_path)
    client = client_for(monkeypatch, service)
    _, path = bundle

    pending = client.post(
        "/api/v1/replication/import", json={"path": str(path), "overwrite": False}
    )
    approval_id = pending.json()["detail"]["approval_id"]
    service.approvals.approve(approval_id)

    changed = client.post(
        "/api/v1/replication/import",
        json={
            "path": str(path),
            "overwrite": True,  # different exact parameters
            "approval_id": approval_id,
            "idempotency_key": "changed",
        },
    )
    assert changed.status_code == 403
    assert changed.json()["detail"]["status"] == "denied"


def test_revoked_import_capability_blocks_the_route(tmp_path, bundle, monkeypatch):
    service, manager = build(tmp_path)
    client = client_for(monkeypatch, service)
    _, path = bundle
    manager.revoke("replication:import")

    denied = client.post(
        "/api/v1/replication/import", json={"path": str(path), "overwrite": False}
    )

    assert denied.status_code == 403
    assert "replication:import" in str(denied.json()["detail"]["error"])


def test_export_is_gated_and_replay_does_not_create_a_second_bundle(
    tmp_path, bundle, monkeypatch
):
    service, _ = build(tmp_path)
    client = client_for(monkeypatch, service)

    first = client.post("/api/v1/replication/export?idempotency_key=export-1")
    replay = client.post("/api/v1/replication/export?idempotency_key=export-1")

    assert first.status_code == replay.status_code == 200
    assert first.json()["invocation_receipt"]["action_name"] == "export"
    assert replay.json()["invocation_receipt"]["duplicate"] is True
    assert first.json()["path"] == replay.json()["path"]
