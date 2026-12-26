"""Peer sync state persistence, validation and conflict route regressions."""

from __future__ import annotations

import pytest

import synapse.replication.peer_sync as peer_sync

pytestmark = pytest.mark.unit


def _manager(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_PEER_SYNC_PATH", str(tmp_path / "peer_sync.json"))
    monkeypatch.setattr(peer_sync, "_PEER_SYNC", None)
    return peer_sync.get_peer_sync_manager()


def test_peer_state_persists_and_newer_remote_version_wins(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    manager.register_peer("peer-a", "https://peer-a.invalid")
    applied = manager.apply_remote("prefs", "v1", 1, "peer-a")
    assert applied["status"] == "applied"

    reloaded = peer_sync.PeerSyncManager(tmp_path / "peer_sync.json")
    assert reloaded.peers()[0]["peer_id"] == "peer-a"
    newer = reloaded.apply_remote("prefs", "v2", 2, "peer-a")
    assert newer["status"] == "applied"

    stale = reloaded.apply_remote("prefs", "old", 1, "peer-b")
    assert stale["status"] == "conflict"
    assert reloaded.conflicts()
    # Contact conflicts are persisted too, not only held in memory.
    again = peer_sync.PeerSyncManager(tmp_path / "peer_sync.json")
    assert again.conflicts()
    # Repeating the exact same stale payload is idempotent and does not grow.
    repeat = again.apply_remote("prefs", "old", 1, "peer-b")
    assert repeat["status"] == "conflict"
    assert len(again.conflicts()) == 1


def test_peer_conflict_resolution_clears_persisted_conflict(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    assert manager.apply_remote("prefs", "v2", 2, "peer-a")["status"] == "applied"
    conflict = manager.apply_remote("prefs", "v1", 1, "peer-b")
    assert conflict["status"] == "conflict"
    resolved = manager.resolve_conflict("prefs", 2, "v2")
    assert resolved["status"] == "resolved"
    assert manager.conflicts() == []
    assert manager._state["prefs"]["value"] == "v2"
    rejected = manager.resolve_conflict("prefs", 1, "older")
    assert rejected["status"] == "not_found"
    assert manager.resolve_conflict("missing", 1, "x")["status"] == "not_found"


def test_peer_url_validation_and_corrupt_state_fail_closed(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    for bad in (
        "http://example.com",
        "https://user:pass@example.com",
        "https://example.com/path",
        "https://example.com/?q=1",
        "https://127.0.0.1",
        "https://10.0.0.1",
        "file:///etc/passwd",
        "not-a-url",
    ):
        with pytest.raises(peer_sync.PeerSyncError):
            manager.register_peer("peer-x", bad)
    assert manager.peers() == []

    state_file = tmp_path / "peer_sync.json"
    state_file.write_text("{not-json", encoding="utf-8")
    with pytest.raises(peer_sync.PeerSyncError):
        peer_sync.PeerSyncManager(state_file)


def _http_client(tmp_path, monkeypatch):
    from synapse.api.app import app
    from synapse.api.invocation_service import InvocationService
    from synapse.api.platform_actions import register_platform_actions
    from synapse.api.workspace_store import WorkspaceStore
    from synapse.core.invocation_store import SqliteInvocationStore
    from synapse.security.approval_authority import ApprovalAuthority
    from synapse.security.capability_manager import CapabilityManager
    from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("SYNAPSE_PEER_SYNC_PATH", str(tmp_path / "peer_sync.json"))
    monkeypatch.setattr(peer_sync, "_PEER_SYNC", None)
    manager = CapabilityManager()
    for capability in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(capability)
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(WorkspaceStore(tmp_path / "workspace.sqlite3")),
    )
    register_platform_actions(service)
    monkeypatch.setattr("synapse.api.invocation_service.get_invocation_service", lambda: service)
    from fastapi.testclient import TestClient

    return TestClient(app), service, peer_sync.get_peer_sync_manager()


def test_resolve_conflict_http_route_requires_approval_and_existing_conflict(tmp_path, monkeypatch):
    client, service, manager = _http_client(tmp_path, monkeypatch)
    payload = {"key": "prefs", "chosen_version": 3, "value": "v3"}
    pending = client.post("/api/v1/replication/sync/resolve", json=payload)
    assert pending.status_code == 403
    detail = pending.json()["detail"]
    assert detail["status"] == "approval_required"
    assert service.approvals.approve(detail["approval_id"]) is not None
    missing = client.post(
        "/api/v1/replication/sync/resolve",
        params={"approval_id": detail["approval_id"]},
        headers={"Idempotency-Key": "resolve-missing-1"},
        json=payload,
    )
    assert missing.status_code == 409

    assert manager.apply_remote("prefs", "v2", 2, "peer-a")["status"] == "applied"
    assert manager.apply_remote("prefs", "v1", 1, "peer-b")["status"] == "conflict"
    payload = {"key": "prefs", "chosen_version": 2, "value": "v2"}
    pending = client.post("/api/v1/replication/sync/resolve", json=payload)
    assert pending.status_code == 403
    approval_id = pending.json()["detail"]["approval_id"]
    assert service.approvals.approve(approval_id) is not None
    result = client.post(
        "/api/v1/replication/sync/resolve",
        params={"approval_id": approval_id},
        headers={"Idempotency-Key": "resolve-1"},
        json=payload,
    )
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["status"] == "resolved"
    assert body["protocol_version"] == "1.0"
    assert body["invocation_receipt"]["action_type"] == "replica"
