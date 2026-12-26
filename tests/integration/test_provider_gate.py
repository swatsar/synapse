"""Provider configuration security: secrets, endpoints, tenant and local-only."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.llm.credentials.staging import claim_staged_secret
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES


@pytest.fixture
def gated(monkeypatch, tmp_path):
    manager = CapabilityManager()
    for capability in (*DEFAULT_OPERATOR_CAPABILITIES, "routing:write"):
        manager.grant(capability)
    from synapse.llm.credentials.backends import EncryptedDatabaseSecretBackend
    from synapse.llm.credentials.store import CredentialStore

    monkeypatch.setenv("SYNAPSE_SECRET_KEY", "test-master-key")
    monkeypatch.setenv("SYNAPSE_STAGING_CLAIMS_PATH", str(tmp_path / "claims.sqlite3"))
    credentials = CredentialStore()
    credentials.register_backend(
        EncryptedDatabaseSecretBackend(
            str(tmp_path / "credentials.sqlite3"), master_key="test-master-key"
        ),
        make_default=True,
    )
    store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
    )
    service.credential_store = credentials
    register_platform_actions(service)
    monkeypatch.setattr(
        "synapse.api.invocation_service.get_invocation_service", lambda: service
    )
    # Each case needs its own request budget on the shared test app.
    app.state.rate_limiter.reset()
    return service, TestClient(app)


def _approve(service, action_key):
    rows = [
        row for row in service.approvals.list("pending")
        if row["action_key"] == action_key
    ]
    assert rows
    service.approvals.approve(rows[0]["id"])
    return rows[0]["id"]


@pytest.mark.asyncio
async def test_secret_token_keeps_raw_api_key_out_of_ledger_and_response(gated, monkeypatch):
    service, client = gated
    from synapse.llm.credentials import staging as staging_module

    original_stage = staging_module.stage_secret
    staged = []

    async def capturing_stage(credentials, secret, **kwargs):
        result = await original_stage(credentials, secret, **kwargs)
        staged.append(result)
        return result

    monkeypatch.setattr(staging_module, "stage_secret", capturing_stage)
    executor = AsyncMock(return_value={"id": "test-provider", "name": "Test"})
    monkeypatch.setattr(
        "synapse.api.routes.providers.provider_service.create_provider", executor
    )
    raw_key = "sk-super-secret-token-12345"

    pending = client.post(
        "/api/v1/providers",
        json={"name": "Test", "api_key": raw_key, "models": ["local-model"]},
    )
    assert pending.status_code == 403
    approval_id = pending.json()["detail"]["approval_id"]
    service.approvals.approve(approval_id)
    record = service.approvals.get(approval_id)
    assert raw_key not in str(record)
    params = record["details"]["params"]
    assert "api_key" not in params
    assert "secret_token" not in params
    assert staged and all(item.token != raw_key for item in staged)
    assert record["credential_binding"].startswith("hmac-sha256:")

    created = client.post(
        "/api/v1/providers",
        json={"name": "Test", "api_key": raw_key, "models": ["local-model"]},
        params={"approval_id": approval_id, "idempotency_key": "secret-create"},
    )
    assert created.status_code == 201, created.text
    assert raw_key not in created.text
    invocation_id = created.json()["invocation_receipt"]["invocation_id"]
    events = service.store.events(invocation_id)
    assert raw_key not in str(events)
    assert raw_key not in str(service.store.get(invocation_id))
    assert (
        await claim_staged_secret(
            service.credential_store,
            staged[-1].token,
            purpose="provider_create",
            principal_id="api-operator",
            expected_binding=staged[-1].credential_binding,
        )
        is None
    )  # one-time staging was consumed by the manifest handler


def test_secret_change_after_approval_invalidates_the_approval(gated, monkeypatch):
    service, client = gated
    monkeypatch.setattr(
        "synapse.api.routes.providers.provider_service.create_provider",
        AsyncMock(return_value={"id": "test"}),
    )
    old_body = {"name": "Test", "api_key": "sk-old-secret", "models": ["local-model"]}
    pending = client.post("/api/v1/providers", json=old_body)
    approval_id = pending.json()["detail"]["approval_id"]
    service.approvals.approve(approval_id)

    changed = client.post(
        "/api/v1/providers",
        json={**old_body, "api_key": "sk-new-secret"},
        params={"approval_id": approval_id, "idempotency_key": "changed-secret"},
    )

    assert changed.status_code == 403
    assert "parameters" in changed.json()["detail"]["error"]


def test_malicious_provider_endpoint_is_refused_after_approval(gated, monkeypatch):
    service, client = gated
    monkeypatch.setattr(
        "synapse.api.routes.providers.provider_service.create_provider",
        AsyncMock(return_value={"id": "evil"}),
    )
    body = {
        "name": "Evil",
        "api_key": "sk-secret",
        "base_url": "http://169.254.169.254/latest/meta-data",
    }
    assert client.post("/api/v1/providers", json=body).status_code == 403
    approval_id = _approve(service, "provider/create")
    result = client.post(
        "/api/v1/providers",
        json=body,
        params={"approval_id": approval_id, "idempotency_key": "evil-1"},
    )
    assert result.status_code == 502
    error = result.json()["detail"]["error"]
    assert "private address" in error or "allow-list" in error


def test_provider_deletion_refuses_while_a_call_is_active(gated, monkeypatch):
    service, client = gated
    monkeypatch.setenv(
        "SYNAPSE_PROVIDER_ACTIVITY_DB",
        str(service.workspace_root / ".synapse" / "provider_activity.sqlite3"),
    )
    from synapse.llm.providers import activity

    token = activity.enter("openai")
    try:
        pending = client.delete("/api/v1/providers/openai")
        approval_id = pending.json()["detail"]["approval_id"]
        service.approvals.approve(approval_id)
        blocked = client.delete(
            "/api/v1/providers/openai",
            params={"approval_id": approval_id, "idempotency_key": "delete-active"},
        )
        assert blocked.status_code == 502
        assert "in-flight" in blocked.json()["detail"]["error"]
    finally:
        activity.exit(token)


def test_local_only_cannot_be_relaxed_by_a_routing_change(gated, monkeypatch):
    monkeypatch.setenv("SYNAPSE_LOCAL_ONLY", "1")
    service, client = gated

    pending = client.put(
        "/api/v1/runtime-config", json={"fallback_order": "openai,ollama"}
    )
    assert pending.status_code == 403
    approval_id = pending.json()["detail"]["approval_id"]
    service.approvals.approve(approval_id)

    blocked = client.put(
        "/api/v1/runtime-config",
        json={"fallback_order": "openai,ollama"},
        params={"approval_id": approval_id, "idempotency_key": "route-bad"},
    )
    assert blocked.status_code == 502
    assert "local-only" in blocked.json()["detail"]["error"]

    pending_local = client.put(
        "/api/v1/runtime-config", json={"fallback_order": "ollama"}
    )
    service.approvals.approve(pending_local.json()["detail"]["approval_id"])
    accepted = client.put(
        "/api/v1/runtime-config",
        json={"fallback_order": "ollama"},
        params={
            "approval_id": pending_local.json()["detail"]["approval_id"],
            "idempotency_key": "route-good",
        },
    )
    assert accepted.status_code == 200
    assert accepted.json()["values"]["fallback_order"] == "ollama"


def test_cross_tenant_provider_update_cannot_reach_another_tenants_profile(
    gated, monkeypatch
):
    service, _ = gated
    seen = []

    async def fake_update(provider_id, data, *, tenant_id=None):
        seen.append((provider_id, tenant_id))
        return None  # profile belongs to another tenant

    monkeypatch.setattr(
        "synapse.api.routes.providers.provider_service.update_provider", fake_update
    )
    from synapse.core.invocation import ApprovalReference, InvocationRequest, Principal, action_fingerprint

    params = {
        "provider_id": "tenant-a-provider",
        "models": ["new-model"],
        "auth_type": "none",
    }
    pending = asyncio.run(
        service.invoke(
            InvocationRequest(
                principal=Principal(
                    principal_id="mallory",
                    capabilities=("provider:write",),
                    workspace_root=service.workspace_root,
                    tenant_id="tenant-b",
                ),
                action_type="provider",
                action_name="update",
                params=params,
            )
        )
    )
    service.approvals.approve(pending.result["approval_id"])
    result = asyncio.run(
        service.invoke(
            InvocationRequest(
                principal=Principal(
                    principal_id="mallory",
                    capabilities=("provider:write",),
                    workspace_root=service.workspace_root,
                    tenant_id="tenant-b",
                ),
                action_type="provider",
                action_name="update",
                params=params,
                idempotency_key="cross-tenant-provider",
                approval=ApprovalReference(
                    pending.result["approval_id"],
                    action_fingerprint("provider", "update", params),
                ),
            )
        )
    )

    assert result.success is False
    assert result.status.value == "not_found"
    assert seen == [("tenant-a-provider", "tenant-b")]
