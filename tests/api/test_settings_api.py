"""Tests for Settings API.

Following TDD: Write tests first, then implement.
"""

import uuid

import pytest
from fastapi.testclient import TestClient

PROTOCOL_VERSION = "1.0"


@pytest.fixture
def client():
    """Create test client."""
    from synapse.api.app import app

    with TestClient(app) as test_client:
        yield test_client


def _approved(client, method: str, path: str, **kwargs):
    """Call a gated endpoint, complete its one-shot approval, and retry."""
    call = getattr(client, method)
    first = call(path, **kwargs)
    if first.status_code != 403:
        return first
    detail = first.json().get("detail") or {}
    assert detail.get("status") == "approval_required", first.text
    assert detail.get("requires_approval") is True
    approval_id = detail["approval_id"]
    approved = client.post(f"/api/v1/platform/approvals/{approval_id}/approve")
    assert approved.status_code == 200, approved.text
    headers = dict(kwargs.pop("headers", {}) or {})
    headers["Idempotency-Key"] = headers.get("Idempotency-Key") or f"test-{uuid.uuid4().hex}"
    params = dict(kwargs.pop("params", {}) or {})
    params["approval_id"] = approval_id
    return call(path, params=params, headers=headers, **kwargs)


# === SYSTEM SETTINGS ===


@pytest.mark.api
@pytest.mark.tdd
def test_get_system_settings(client):
    """Test getting system settings."""
    response = client.get("/api/v1/settings/system")
    assert response.status_code == 200
    data = response.json()
    assert "settings" in data
    assert data["protocol_version"] == PROTOCOL_VERSION


@pytest.mark.api
@pytest.mark.tdd
def test_update_system_settings(client):
    """Test updating system settings."""
    response = client.put("/api/v1/settings/system", json={"log_level": "DEBUG", "max_agents": 10})
    assert response.status_code == 501
    assert "read-only" in response.json()["detail"]


# === SECURITY SETTINGS ===


@pytest.mark.api
@pytest.mark.tdd
def test_get_security_settings(client):
    """Test getting security settings."""
    response = client.get("/api/v1/settings/security")
    assert response.status_code == 200
    data = response.json()
    assert "settings" in data


@pytest.mark.api
@pytest.mark.tdd
def test_update_security_settings(client):
    """Test updating security settings."""
    response = client.put(
        "/api/v1/settings/security",
        json={"require_approval_for_risk": 3, "rate_limit_per_minute": 60},
    )
    assert response.status_code == 501


# === MEMORY SETTINGS ===


@pytest.mark.api
@pytest.mark.tdd
def test_get_memory_settings(client):
    """Test getting memory settings."""
    response = client.get("/api/v1/settings/memory")
    assert response.status_code == 200
    data = response.json()
    assert "settings" in data


# === CONNECTOR SETTINGS ===


@pytest.mark.api
@pytest.mark.tdd
def test_get_connector_settings(client):
    """Test getting connector settings."""
    response = client.get("/api/v1/settings/connectors")
    assert response.status_code == 200
    data = response.json()
    assert "settings" in data


@pytest.mark.api
@pytest.mark.tdd
def test_update_telegram_settings(client):
    """Test updating Telegram settings."""
    response = client.put(
        "/api/v1/settings/connectors/telegram", json={"enabled": True, "token": "test_token"}
    )
    assert response.status_code == 501


# === ENVIRONMENT VARIABLES ===


@pytest.mark.api
@pytest.mark.tdd
def test_list_env_vars(client):
    """Test listing environment variables."""
    response = client.get("/api/v1/settings/env")
    assert response.status_code == 200
    data = response.json()
    assert "variables" in data


@pytest.mark.api
@pytest.mark.tdd
def test_set_env_var(client):
    """Test setting an allowed environment variable override via approval."""
    response = _approved(
        client, "post", "/api/v1/settings/env", json={"key": "SYNAPSE_LOG_LEVEL", "value": "DEBUG"}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["key"] == "SYNAPSE_LOG_LEVEL"
    assert data["pending_restart"] is True
    assert data["invocation_receipt"]["action_name"] == "set_env"


@pytest.mark.api
@pytest.mark.tdd
def test_set_env_var_rejects_unknown_key(client):
    """Unknown keys must not be persisted."""
    response = client.post("/api/v1/settings/env", json={"key": "TEST_VAR", "value": "test_value"})
    assert response.status_code == 400


@pytest.mark.api
@pytest.mark.tdd
def test_delete_env_var(client):
    """Test deleting an environment variable override via approval."""
    created = _approved(
        client,
        "post",
        "/api/v1/settings/env",
        json={
            "key": "SYNAPSE_LOG_LEVEL",
            "value": "DEBUG",
        },
    )
    assert created.status_code == 200
    response = _approved(client, "delete", "/api/v1/settings/env/SYNAPSE_LOG_LEVEL")
    assert response.status_code == 200
    assert response.json()["removed"] is True


# === BACKUP/RESTORE ===


@pytest.mark.api
@pytest.mark.tdd
def test_create_backup(client):
    """Test creating a backup through the invocation gate."""
    response = client.post("/api/v1/settings/backup")
    assert response.status_code == 200
    data = response.json()
    assert "backup_id" in data
    assert data["invocation_receipt"]["action_name"] == "backup"


@pytest.mark.api
@pytest.mark.tdd
def test_list_backups(client):
    """Test listing backups."""
    response = client.get("/api/v1/settings/backups")
    assert response.status_code == 200
    data = response.json()
    assert "backups" in data


@pytest.mark.api
@pytest.mark.tdd
def test_restore_backup(client):
    """Restoring requires approval and then reports not found for a fake id."""
    response = _approved(client, "post", "/api/v1/settings/restore/backup_123")
    assert response.status_code == 404


@pytest.mark.api
def test_restore_backup_writes_pending_marker_after_approval(tmp_path, monkeypatch):
    from synapse.api.app import app

    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path / "workspace"))
    monkeypatch.setenv("SYNAPSE_DB_PATH", str(tmp_path / "memory.sqlite3"))
    monkeypatch.setenv("SYNAPSE_BACKUP_DIR", str(tmp_path / "backups"))
    (tmp_path / "workspace").mkdir()
    with TestClient(app) as client:
        created = client.post("/api/v1/settings/backup")
        assert created.status_code == 200, created.text
        backup_id = created.json()["backup_id"]
        first = client.post(f"/api/v1/settings/restore/{backup_id}")
        assert first.status_code == 403
        detail = first.json()["detail"]
        assert detail["status"] == "approval_required"
        approval_id = detail["approval_id"]
        assert client.post(f"/api/v1/platform/approvals/{approval_id}/approve").status_code == 200
        restored = client.post(
            f"/api/v1/settings/restore/{backup_id}",
            params={"approval_id": approval_id},
            headers={"Idempotency-Key": f"restore-{backup_id}"},
        )
        assert restored.status_code == 200, restored.text
        body = restored.json()
        assert body["status"] == "pending_offline"
        assert body["invocation_receipt"]["action_name"] == "restore"
        marker = tmp_path / "workspace" / ".synapse" / "restore_pending" / f"{backup_id}.json"
        assert marker.is_file()
