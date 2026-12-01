"""Gated model declaration, verified download and activation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.models import ModelManifest, ModelRegistry
from synapse.models.secure_download import artifact_digest
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES


@pytest.fixture
def gated(tmp_path, monkeypatch):
    manager = CapabilityManager()
    for capability in (*DEFAULT_OPERATOR_CAPABILITIES, "model:manage", "model:download", "model:activate"):
        manager.grant(capability)
    store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
    )
    register_platform_actions(service)
    monkeypatch.setattr(
        "synapse.api.invocation_service.get_invocation_service", lambda: service
    )
    monkeypatch.setattr(app.state, "container", None, raising=False)
    monkeypatch.setattr(app.state, "invocation_service", service, raising=False)
    monkeypatch.setenv("SYNAPSE_MODEL_DIR", str(tmp_path / "models"))
    registry = ModelRegistry(tmp_path / "models")
    monkeypatch.setattr("synapse.models.registry._default_registry", registry)
    return service, registry, TestClient(app)


def _approve(service, action_key):
    rows = [
        row for row in service.approvals.list("pending")
        if row["action_key"] == action_key
    ]
    assert rows
    service.approvals.approve(rows[0]["id"])
    return rows[0]["id"]


def _install_fake_download(registry, payload: dict[str, str]):
    def fake_download(model_id: str):
        target = registry.root / model_id.replace("/", "--")
        target.mkdir(parents=True, exist_ok=True)
        for name, content in payload.items():
            (target / name).write_text(content, encoding="utf-8")
        manifest = registry.get(model_id)
        return registry.declare(
            manifest.model_copy(update={"local_path": str(target), "status": "downloaded"})
        )

    registry.download = fake_download


def _declare(client, service, body, key):
    pending = client.post("/api/v1/runtime-config/models", json=body)
    assert pending.status_code == 403
    approval_id = _approve(service, "model/declare")
    return client.post(
        "/api/v1/runtime-config/models",
        json=body,
        params={"approval_id": approval_id, "idempotency_key": key},
    )


def test_model_declare_requires_capability_and_approval(gated, monkeypatch):
    service, registry, client = gated
    monkeypatch.setattr(service, "capability_manager", CapabilityManager())
    body = {"model_id": "local/demo", "source": "org/demo"}
    assert client.post("/api/v1/runtime-config/models", json=body).status_code == 403
    assert registry.get("local/demo") is None


def test_malicious_model_source_is_refused(gated):
    service, registry, client = gated
    declared = _declare(
        client,
        service,
        {"model_id": "bad", "source": "http://169.254.169.254/latest"},
        "model-bad-source",
    )
    assert declared.status_code == 502
    assert "allow-list" in declared.json()["detail"]["error"] or "model source" in declared.json()["detail"]["error"]


def test_download_verifies_hash_then_allows_activation(gated):
    service, registry, client = gated
    payload = {"config.json": json.dumps({"model_type": "demo"})}
    expected = artifact_digest(Path(registry.root / "org--demo"), max_bytes=1_000_000)
    # Compute the expected digest from a staging directory with identical content.
    staging = registry.root / "expected"
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "config.json").write_text(payload["config.json"], encoding="utf-8")
    expected = artifact_digest(staging, max_bytes=1_000_000)
    assert expected is not None

    _install_fake_download(registry, payload)
    declared = _declare(
        client,
        service,
        {
            "model_id": "org/demo",
            "source": "org/demo",
            "revision": "main",
        },
        "model-declare-ok",
    )
    assert declared.status_code == 200

    # Activation before verification must be refused.
    pending = client.post(
        "/api/v1/runtime-config/models/org/demo/activate",
        params={"idempotency_key": "activate-early"},
    )
    assert pending.status_code == 403
    service.approvals.approve(pending.json()["detail"]["approval_id"])
    early = client.post(
        "/api/v1/runtime-config/models/org/demo/activate",
        params={"approval_id": pending.json()["detail"]["approval_id"], "idempotency_key": "activate-early"},
    )
    assert early.status_code == 403
    assert "checksum-verified" in early.json()["detail"]["error"]

    # Download with the declared expected checksum.
    service.models_expected_hash = expected[0]
    manifest = registry.get("org/demo")
    registry.declare(manifest.model_copy(update={"artifact_hash": expected[0]}))
    pending = client.post(
        "/api/v1/runtime-config/models/download",
        json={"model_id": "org/demo"},
    )
    assert pending.status_code == 403
    approval_id = pending.json()["detail"]["approval_id"]
    service.approvals.approve(approval_id)
    downloaded = client.post(
        "/api/v1/runtime-config/models/download",
        json={"model_id": "org/demo"},
        params={"approval_id": approval_id, "idempotency_key": "download-1"},
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.json()["model"]["status_detail"] == "artifact_verified"
    assert downloaded.json()["model"]["artifact_hash"] == expected[0]

    pending = client.post(
        "/api/v1/runtime-config/models/org/demo/activate",
        params={"idempotency_key": "activate-ok"},
    )
    service.approvals.approve(pending.json()["detail"]["approval_id"])
    active = client.post(
        "/api/v1/runtime-config/models/org/demo/activate",
        params={"approval_id": pending.json()["detail"]["approval_id"], "idempotency_key": "activate-ok"},
    )
    assert active.status_code == 200
    assert active.json()["model"]["status"] == "active"


def test_checksum_mismatch_prevents_activation_and_cleans_up(gated):
    service, registry, client = gated
    _install_fake_download(registry, {"config.json": '{"model_type":"tampered"}'})
    _declare(
        client, service, {"model_id": "org/tampered", "source": "org/tampered"},
        "model-tampered",
    )
    manifest = registry.get("org/tampered")
    registry.declare(manifest.model_copy(update={"artifact_hash": "0" * 64}))

    pending = client.post(
        "/api/v1/runtime-config/models/download",
        json={"model_id": "org/tampered"},
    )
    service.approvals.approve(pending.json()["detail"]["approval_id"])
    failed = client.post(
        "/api/v1/runtime-config/models/download",
        json={"model_id": "org/tampered"},
        params={"approval_id": pending.json()["detail"]["approval_id"], "idempotency_key": "download-tampered"},
    )
    assert failed.status_code == 502
    assert "checksum" in failed.json()["detail"]["error"]
    assert not (registry.root / "org--tampered").exists()
    assert registry.get("org/tampered").status == "declared"


def test_oversized_artifact_is_refused(gated, monkeypatch):
    service, registry, client = gated
    monkeypatch.setenv("SYNAPSE_MODEL_MAX_BYTES", "20")
    _install_fake_download(registry, {"config.json": "x" * 100})
    _declare(
        client, service, {"model_id": "org/big", "source": "org/big"}, "model-big"
    )
    pending = client.post(
        "/api/v1/runtime-config/models/download", json={"model_id": "org/big"}
    )
    service.approvals.approve(pending.json()["detail"]["approval_id"])
    failed = client.post(
        "/api/v1/runtime-config/models/download",
        json={"model_id": "org/big"},
        params={"approval_id": pending.json()["detail"]["approval_id"], "idempotency_key": "download-big"},
    )
    assert failed.status_code == 502
    assert "size limit" in failed.json()["detail"]["error"]


def test_symlink_escape_is_refused(gated):
    from synapse.models.secure_download import resolve_inside

    _, registry, _ = gated
    outside = registry.root.parent / "outside"
    outside.mkdir(exist_ok=True)
    link = registry.root / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this filesystem")
    assert resolve_inside(registry.root, link) is None
