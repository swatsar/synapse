"""End-to-end security tests for platform actions and the legacy entry point.

The HTTP layer is real, the invocation service is real, the approval store and
idempotency ledger are real. Only external devices/LLMs are absent. Nothing in
the authorization mechanism is mocked.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app, create_app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.checkpoint import CheckpointManager
from synapse.core.checkpoint_store import SqliteCheckpointStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.integrations.codex_engine import CodexEngine
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES


class FailingCheckpointManager:
    def create_checkpoint(self, **kwargs):
        raise RuntimeError("disk full")


def build_service(
    tmp_path: Path,
    *,
    capabilities=DEFAULT_OPERATOR_CAPABILITIES,
    checkpoint_manager=None,
    codex: CodexEngine | None = None,
):
    manager = CapabilityManager()
    for capability in capabilities:
        manager.grant(capability)
    store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
        checkpoint_manager=checkpoint_manager,
    )
    register_platform_actions(service)
    return service


@pytest.fixture
def client():
    # No ``with`` block: the global app lifespan would replace the injected
    # container with one bound to the repository root.
    return TestClient(app)


def patch_service(monkeypatch, service):
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service",
        lambda: service,
    )


def test_platform_action_without_capability_never_reaches_executor(
    client, monkeypatch, tmp_path
):
    service = build_service(tmp_path, capabilities=())
    patch_service(monkeypatch, service)

    def _must_not_run(*args, **kwargs):
        raise AssertionError("security auditor must not run without fs:read")

    monkeypatch.setattr(
        "synapse.security.audit_scanner.get_security_auditor", _must_not_run
    )
    response = client.post(
        "/api/v1/platform/security/audit", json={"target_dir": str(tmp_path)}
    )
    assert response.status_code == 403
    body = response.json()["detail"]
    assert body["status"] == "denied"
    assert "capabilities" in body["error"].lower()


def test_security_audit_allowed_with_server_resolved_capability(
    client, monkeypatch, tmp_path
):
    service = build_service(tmp_path, capabilities=("fs:read",))
    patch_service(monkeypatch, service)
    response = client.post(
        "/api/v1/platform/security/audit", json={"target_dir": str(tmp_path)}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["invocation_receipt"]["action_type"] == "security"
    assert body["invocation_receipt"]["identity"] == "api-operator"


def test_patch_apply_requires_approval_bound_to_exact_content(
    client, monkeypatch, tmp_path
):
    codex = CodexEngine(tmp_path)
    manager = CheckpointManager(
        store=SqliteCheckpointStore(tmp_path / "checkpoints.sqlite3")
    )
    service = build_service(tmp_path, checkpoint_manager=manager)
    patch_service(monkeypatch, service)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_codex_engine", lambda: codex
    )
    monkeypatch.setattr(
        "synapse.integrations.codex_engine.get_codex_engine", lambda: codex
    )

    target = tmp_path / "hello.txt"
    target.write_text("original", encoding="utf-8")
    body = {
        "patches": [{"file_path": "hello.txt", "updated_content": "updated"}],
        "idempotency_key": "patch-1",
    }

    # 1. Client cannot self-approve: the action is not executed.
    pending = client.post("/api/v1/platform/patches/apply", json=body)
    assert pending.status_code == 403
    detail = pending.json()["detail"]
    assert detail["requires_approval"] is True
    assert target.read_text(encoding="utf-8") == "original"

    # 2. Human approves the exact fingerprint.
    approval_id = detail["approval_id"]
    assert detail["fingerprint"]
    approved = client.post(
        f"/api/v1/platform/approvals/{approval_id}/approve"
    )
    assert approved.status_code == 200

    # 3. The same request now executes once, with a real checkpoint.
    executed = client.post(
        "/api/v1/platform/patches/apply",
        json={**body, "approval_id": approval_id},
    )
    assert executed.status_code == 200, executed.text
    payload = executed.json()
    assert payload["success"] is True
    assert target.read_text(encoding="utf-8") == "updated"
    receipt = payload["invocation_receipt"]
    assert receipt["action_type"] == "patch"
    checkpoint_id = receipt["checkpoint_id"]
    checkpoint = manager.get_checkpoint(uuid.UUID(checkpoint_id))
    assert checkpoint is not None
    artifact = checkpoint.state["artifact_manifest"][0]
    assert artifact["content"] == "original"  # a real, restorable pre-image

    # 4. Replay with the same idempotency key does not patch twice.
    replay = client.post(
        "/api/v1/platform/patches/apply",
        json={**body, "approval_id": approval_id},
    )
    assert replay.status_code == 200
    assert replay.json()["invocation_receipt"]["duplicate"] is True
    assert target.read_text(encoding="utf-8") == "updated"

    # 5. Reusing the same key for different content is a conflict.
    conflict = client.post(
        "/api/v1/platform/patches/apply",
        json={
            "patches": [{"file_path": "hello.txt", "updated_content": "evil"}],
            "idempotency_key": "patch-1",
        },
    )
    assert conflict.status_code == 409
    assert target.read_text(encoding="utf-8") == "updated"


def test_consumed_approval_cannot_authorize_modified_action(
    client, monkeypatch, tmp_path
):
    codex = CodexEngine(tmp_path)
    manager = CheckpointManager(
        store=SqliteCheckpointStore(tmp_path / "checkpoints.sqlite3")
    )
    service = build_service(tmp_path, checkpoint_manager=manager)
    patch_service(monkeypatch, service)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_codex_engine", lambda: codex
    )
    monkeypatch.setattr(
        "synapse.integrations.codex_engine.get_codex_engine", lambda: codex
    )
    (tmp_path / "hello.txt").write_text("original", encoding="utf-8")

    first = client.post(
        "/api/v1/platform/patches/apply",
        json={
            "patches": [{"file_path": "hello.txt", "updated_content": "first"}],
            "idempotency_key": "a",
        },
    )
    approval_id = first.json()["detail"]["approval_id"]
    client.post(f"/api/v1/platform/approvals/{approval_id}/approve")
    ok = client.post(
        "/api/v1/platform/patches/apply",
        json={
            "patches": [{"file_path": "hello.txt", "updated_content": "first"}],
            "idempotency_key": "a",
            "approval_id": approval_id,
        },
    )
    assert ok.status_code == 200

    altered = client.post(
        "/api/v1/platform/patches/apply",
        json={
            "patches": [{"file_path": "hello.txt", "updated_content": "second"}],
            "idempotency_key": "b",
            "approval_id": approval_id,
        },
    )
    assert altered.status_code == 403
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "first"


def test_required_checkpoint_failure_blocks_patch_execution(
    client, monkeypatch, tmp_path
):
    codex = CodexEngine(tmp_path)
    service = build_service(
        tmp_path, checkpoint_manager=FailingCheckpointManager()
    )
    patch_service(monkeypatch, service)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_codex_engine", lambda: codex
    )
    monkeypatch.setattr(
        "synapse.integrations.codex_engine.get_codex_engine", lambda: codex
    )
    (tmp_path / "hello.txt").write_text("original", encoding="utf-8")
    body = {
        "patches": [{"file_path": "hello.txt", "updated_content": "updated"}],
        "idempotency_key": "checkpoint-fail",
    }
    pending = client.post("/api/v1/platform/patches/apply", json=body)
    approval_id = pending.json()["detail"]["approval_id"]
    client.post(f"/api/v1/platform/approvals/{approval_id}/approve")

    failed = client.post(
        "/api/v1/platform/patches/apply",
        json={**body, "approval_id": approval_id},
    )
    assert failed.status_code == 400
    assert failed.json()["detail"]["status"] == "failed"
    assert (tmp_path / "hello.txt").read_text(encoding="utf-8") == "original"


def test_slash_skill_bypass_is_refused(client, monkeypatch, tmp_path):
    service = build_service(tmp_path)
    patch_service(monkeypatch, service)
    response = client.post(
        "/api/v1/platform/slash/execute",
        json={"command": "/skills run security_scan {\"target_dir\": \".\"}"},
    )
    assert response.status_code == 404
    assert "disabled" in response.json()["detail"]["error"]


def test_slash_browser_bypass_is_refused(client, monkeypatch, tmp_path):
    service = build_service(tmp_path)
    patch_service(monkeypatch, service)
    response = client.post(
        "/api/v1/platform/slash/execute",
        json={"command": "/browser https://example.com"},
    )
    assert response.status_code == 404
    assert "disabled" in response.json()["detail"]["error"]


def test_high_risk_slash_command_requires_parameter_bound_approval(
    client, monkeypatch, tmp_path
):
    service = build_service(tmp_path)
    patch_service(monkeypatch, service)

    def _must_not_run(*args, **kwargs):
        raise AssertionError("a risk-3 slash command must not execute unapproved")

    monkeypatch.setattr(
        "synapse.interfaces.slash_engine.get_slash_engine", _must_not_run
    )
    response = client.post(
        "/api/v1/platform/slash/execute",
        json={"command": "/optimize release the workspace"},
    )
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["requires_approval"] is True
    assert detail["action_key"] == "slash/optimize"
    assert detail["approval_id"]


def test_risk_three_skill_requires_approval(client, monkeypatch, tmp_path):
    service = build_service(tmp_path)
    patch_service(monkeypatch, service)

    from synapse.skills.library import get_skill_library

    calls = {"count": 0}

    def _counting_handler(**kwargs):
        calls["count"] += 1
        return {"success": True}

    skill = get_skill_library().get("browser_navigate")
    assert skill is not None
    monkeypatch.setattr(skill, "handler", _counting_handler)

    response = client.post(
        "/api/v1/platform/skills/browser_navigate/execute",
        json={"url": "https://example.com"},
    )
    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["requires_approval"] is True
    assert detail["action_key"] == "skill/browser_navigate"
    assert detail["approval_id"]
    assert calls["count"] == 0


def test_legacy_task_route_without_capabilities_is_denied():
    orchestrator = MagicMock()
    orchestrator.handle = AsyncMock(return_value={"status": "completed"})
    legacy = create_app(orchestrator=orchestrator, operator_capabilities=[])
    client = TestClient(legacy)
    response = client.post("/task", json={"task": "do something"})
    assert response.status_code == 403
    orchestrator.handle.assert_not_called()


def test_legacy_task_route_with_capabilities_still_works():
    orchestrator = MagicMock()
    orchestrator.handle = AsyncMock(return_value={"status": "completed"})
    legacy = create_app(orchestrator=orchestrator)
    client = TestClient(legacy)
    response = client.post("/task", json={"task": "do something"})
    assert response.status_code == 200
    assert response.json()["status"] == "completed"
    orchestrator.handle.assert_called_once()
