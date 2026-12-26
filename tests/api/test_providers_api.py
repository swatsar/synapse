"""Tests for LLM Providers API.

Following TDD: Write tests first, then implement.
"""
import pytest
from fastapi.testclient import TestClient
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

PROTOCOL_VERSION = "1.0"


@pytest.fixture
def client():
    """Create test client."""
    from synapse.api.app import app
    return TestClient(app)


@pytest.fixture(autouse=True)
def staged_credentials(monkeypatch, tmp_path):
    """Encrypted staging backend with a deterministic test master key."""
    from synapse.llm.credentials.backends import EncryptedDatabaseSecretBackend
    from synapse.llm.credentials.store import CredentialStore

    monkeypatch.setenv("SYNAPSE_SECRET_KEY", "test-master-key")
    monkeypatch.setenv("SYNAPSE_STAGING_CLAIMS_PATH", str(tmp_path / "claims.sqlite3"))
    store = CredentialStore()
    store.register_backend(
        EncryptedDatabaseSecretBackend(
            str(tmp_path / "credentials.sqlite3"), master_key="test-master-key"
        ),
        make_default=True,
    )
    from synapse.api.invocation_service import get_invocation_service

    get_invocation_service().credential_store = store
    yield store


@pytest.fixture
def mock_provider_service():
    """Mock only the provider executor; the invocation gate stays real."""
    with patch("synapse.api.routes.providers.provider_service") as mock:
        mock.active_requests.return_value = 0
        yield mock


def _key(name: str) -> str:
    return f"{name}-{uuid4().hex}"


def approve_last(action_key: str) -> str:
    from synapse.api.invocation_service import get_invocation_service

    service = get_invocation_service()
    rows = [
        row for row in service.approvals.list("pending")
        if row["action_key"] == action_key
    ]
    assert rows, f"no pending approval for {action_key}"
    approval_id = rows[0]["id"]
    assert service.approvals.approve(approval_id) is not None
    return approval_id


# === LIST PROVIDERS ===

@pytest.mark.api
@pytest.mark.tdd
def test_list_providers_returns_empty_list(client):
    """Test listing providers when none exist."""
    response = client.get("/api/v1/providers")
    assert response.status_code == 200
    data = response.json()
    assert "providers" in data
    assert isinstance(data["providers"], list)
    assert data["protocol_version"] == PROTOCOL_VERSION


@pytest.mark.api
@pytest.mark.tdd
def test_list_providers_returns_providers(client, mock_provider_service):
    """Test listing providers when they exist."""
    mock_provider_service.list_providers.return_value = [
        {"id": "openai", "name": "OpenAI", "models": ["gpt-4o"], "priority": 1}
    ]
    response = client.get("/api/v1/providers")
    assert response.status_code == 200
    data = response.json()
    assert len(data["providers"]) == 1
    assert data["providers"][0]["id"] == "openai"


# === GET PROVIDER ===

@pytest.mark.api
@pytest.mark.tdd
def test_get_provider_by_id(client, mock_provider_service):
    """Test getting a specific provider."""
    mock_provider_service.get_provider.return_value = {
        "id": "openai",
        "name": "OpenAI",
        "models": ["gpt-4o"],
        "priority": 1
    }
    response = client.get("/api/v1/providers/openai")
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == "openai"


@pytest.mark.api
@pytest.mark.tdd
def test_get_provider_not_found(client, mock_provider_service):
    """Test getting a non-existent provider."""
    mock_provider_service.get_provider.return_value = None
    response = client.get("/api/v1/providers/nonexistent")
    assert response.status_code == 404


# === CREATE PROVIDER ===

@pytest.mark.api
@pytest.mark.tdd
def test_create_provider_success(client, mock_provider_service):
    """Test creating a new provider."""
    mock_provider_service.create_provider.return_value = {
        "id": "anthropic",
        "name": "Anthropic",
        "api_key": "***",
        "models": ["claude-3.5"],
        "priority": 2
    }
    body = {
        "name": "Anthropic",
        "api_key": "sk-ant-test",
        "models": ["claude-3.5"],
        "priority": 2,
    }
    pending = client.post("/api/v1/providers", json=body)
    assert pending.status_code == 403
    assert pending.json()["detail"]["requires_approval"] is True

    approval_id = approve_last("provider/create")
    response = client.post(
        "/api/v1/providers",
        json=body,
        params={"approval_id": approval_id, "idempotency_key": _key("provider-create-1")},
    )
    assert response.status_code == 201
    data = response.json()
    assert data["id"] == "anthropic"


@pytest.mark.api
@pytest.mark.tdd
def test_create_provider_missing_api_key(client):
    """Test creating provider without API key."""
    response = client.post("/api/v1/providers", json={
        "name": "OpenAI",
        "models": ["gpt-4o"]
    })
    assert response.status_code == 422  # Validation error


# === UPDATE PROVIDER ===

@pytest.mark.api
@pytest.mark.tdd
def test_update_provider_success(client, mock_provider_service):
    """Test updating a provider."""
    mock_provider_service.update_provider.return_value = {
        "id": "openai",
        "name": "OpenAI",
        "models": ["gpt-4o", "gpt-4-turbo"],
        "priority": 1
    }
    body = {"models": ["gpt-4o", "gpt-4-turbo"]}
    pending = client.put("/api/v1/providers/openai", json=body)
    assert pending.status_code == 403

    approval_id = approve_last("provider/update")
    response = client.put(
        "/api/v1/providers/openai",
        json=body,
        params={"approval_id": approval_id, "idempotency_key": _key("provider-update-1")},
    )
    assert response.status_code == 200
    data = response.json()
    assert "gpt-4-turbo" in data["models"]


# === DELETE PROVIDER ===

@pytest.mark.api
@pytest.mark.tdd
def test_delete_provider_success(client, mock_provider_service):
    """Test deleting a provider."""
    mock_provider_service.delete_provider.return_value = True
    assert client.delete("/api/v1/providers/openai").status_code == 403
    approval_id = approve_last("provider/delete")
    response = client.delete(
        "/api/v1/providers/openai",
        params={"approval_id": approval_id, "idempotency_key": _key("provider-delete-1")},
    )
    assert response.status_code == 204


@pytest.mark.api
@pytest.mark.tdd
def test_delete_provider_not_found(client, mock_provider_service):
    """Test deleting a non-existent provider."""
    mock_provider_service.delete_provider.return_value = False
    assert client.delete("/api/v1/providers/nonexistent").status_code == 403
    approval_id = approve_last("provider/delete")
    response = client.delete(
        "/api/v1/providers/nonexistent",
        params={"approval_id": approval_id, "idempotency_key": _key("provider-delete-404")},
    )
    assert response.status_code == 404


# === TEST CONNECTION ===

@pytest.mark.api
@pytest.mark.tdd
def test_provider_test_connection_success(client, mock_provider_service):
    """Test provider connection."""
    mock_provider_service.test_connection.return_value = {
        "success": True,
        "latency_ms": 150,
        "model": "gpt-4o"
    }
    response = client.post(
        "/api/v1/providers/openai/test",
        params={"idempotency_key": _key("provider-test-ok")},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["result"]["success"] is True


@pytest.mark.api
@pytest.mark.tdd
def test_provider_test_connection_failure(client, mock_provider_service):
    """Test provider connection failure."""
    mock_provider_service.test_connection.return_value = {
        "success": False,
        "error": "Invalid API key"
    }
    response = client.post(
        "/api/v1/providers/openai/test",
        params={"idempotency_key": _key("provider-test-fail")},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["result"]["success"] is False


# === MODELS ===

@pytest.mark.api
@pytest.mark.tdd
def test_list_provider_models(client, mock_provider_service):
    """Test listing models for a provider."""
    mock_provider_service.list_models.return_value = [
        {"id": "gpt-4o", "name": "GPT-4o", "context_window": 128000},
        {"id": "gpt-4-turbo", "name": "GPT-4 Turbo", "context_window": 128000}
    ]
    response = client.get("/api/v1/providers/openai/models")
    assert response.status_code == 200
    data = response.json()
    assert len(data["models"]) == 2


# === PRIORITY ===

@pytest.mark.api
@pytest.mark.tdd
def test_set_provider_priority(client, mock_provider_service):
    """Test setting provider priority."""
    mock_provider_service.set_priority.return_value = {
        "id": "openai",
        "priority": 1
    }
    body = {"priority": 1}
    assert client.patch("/api/v1/providers/openai/priority", json=body).status_code == 403
    approval_id = approve_last("provider/priority")
    response = client.patch(
        "/api/v1/providers/openai/priority",
        json=body,
        params={"approval_id": approval_id, "idempotency_key": _key("provider-priority-1")},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["priority"] == 1

