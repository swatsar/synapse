"""Action approval lifecycle: bindings, redaction, decisions and UI-facing API.

The HTTP layer, the approval authority, the workspace store and the invocation
ledger are real. No authorization mechanism is mocked.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import (
    ActionManifest,
    ApprovalReference,
    InvocationRequest,
    Principal,
    action_fingerprint,
)
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager


def build(tmp_path, *, capabilities=("workspace:write",)):
    manager = CapabilityManager()
    for capability in capabilities:
        manager.grant(capability)
    store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
    )
    calls = []

    def handler(request):
        calls.append(dict(request.params))
        return {"success": True}

    service.register(
        ActionManifest(
            action_type="workspace",
            action_name="write",
            required_capabilities=("workspace:write",),
            risk_level=3,
            version="2.1",
        ),
        handler,
    )
    principal = Principal(
        principal_id="alice",
        capabilities=tuple(capabilities),
        workspace_root=tmp_path,
        tenant_id="tenant-a",
    )
    return service, principal, store, calls


def request_for(principal, params, *, key=None, approval=None):
    return InvocationRequest(
        principal=principal,
        action_type="workspace",
        action_name="write",
        params=params,
        idempotency_key=key,
        approval=approval,
    )


@pytest.mark.asyncio
async def test_approval_details_are_redacted_but_fingerprint_uses_real_values(tmp_path):
    service, principal, store, calls = build(tmp_path)
    params = {"file": "a.txt", "api_key": "sk-live-123", "prompt": "secret user text"}
    fingerprint = action_fingerprint("workspace", "write", params)

    pending = await service.invoke(request_for(principal, params))
    assert pending.requires_approval is True
    approval_id = pending.result["approval_id"]
    record = service.approvals.view(approval_id, service.store)

    assert record["details"]["params"]["api_key"] == "<redacted>"
    assert record["details"]["params"]["prompt"] == "<redacted>"
    assert record["details"]["params"]["file"] == "a.txt"
    assert record["details"]["summary"]["fingerprint"] == fingerprint
    assert record["details"]["summary"]["required_capabilities"] == ["workspace:write"]
    assert record["details"]["summary"]["manifest_version"] == "2.1"

    service.approvals.approve(approval_id)
    approved = await service.invoke(
        request_for(
            principal,
            params,
            key="secret-key",
            approval=ApprovalReference(approval_id, fingerprint),
        )
    )
    assert approved.success is True
    assert calls == [params]  # the executor received the real values, not the redaction
    detail = service.approvals.view(approval_id, service.store)
    assert detail["invocation_status"] == "success"
    assert [event["event"] for event in detail["events"]] == [
        "approval_requested",
        "approval_approved",
        "approval_consumed",
    ]


@pytest.mark.asyncio
async def test_approval_is_bound_to_principal_tenant_workspace_and_version(tmp_path):
    service, principal, _, _ = build(tmp_path)
    params = {"file": "a.txt"}
    fingerprint = action_fingerprint("workspace", "write", params)
    pending = await service.invoke(request_for(principal, params))
    approval_id = pending.result["approval_id"]
    service.approvals.approve(approval_id)

    def validate(**overrides):
        kwargs = dict(
            fingerprint=fingerprint,
            workspace_id=str(tmp_path),
            tenant_id="tenant-a",
            principal_id="alice",
            manifest_version="2.1",
        )
        kwargs.update(overrides)
        return service.approvals.validate(approval_id, **kwargs)

    assert validate().ok is True
    assert "principal" in validate(principal_id="bob").reason
    assert "tenant" in validate(tenant_id="tenant-b").reason
    assert "workspace" in validate(workspace_id=str(tmp_path / "other")).reason
    assert "manifest version" in validate(manifest_version="9.9").reason
    assert "parameters" in validate(fingerprint="0" * 64).reason


@pytest.mark.asyncio
async def test_expired_approval_cannot_be_decided_or_consumed(tmp_path):
    service, principal, _, calls = build(tmp_path)
    params = {"file": "a.txt"}
    fingerprint = action_fingerprint("workspace", "write", params)
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    record = service.approvals.request(
        action_key="workspace/write",
        fingerprint=fingerprint,
        risk_level=3,
        details={},
        requested_by=principal.principal_id,
        principal_id=principal.principal_id,
        tenant_id=principal.tenant_id,
        workspace_id=str(tmp_path),
        manifest_version="2.1",
        expires_at=past,
    )
    approval_id = record["id"]

    assert service.approvals.approve(approval_id) is None
    validation = service.approvals.validate(
        approval_id,
        fingerprint,
        principal_id=principal.principal_id,
        tenant_id=principal.tenant_id,
        workspace_id=str(tmp_path),
        manifest_version="2.1",
    )
    assert validation.ok is False
    assert "expired" in validation.reason

    result = await service.invoke(
        request_for(
            principal,
            params,
            key="expired-key",
            approval=ApprovalReference(approval_id, fingerprint),
        )
    )
    assert result.success is False
    assert calls == []


@pytest.mark.asyncio
async def test_concurrent_approval_consumption_is_single_use(tmp_path):
    service, principal, _, _ = build(tmp_path)
    params = {"file": "a.txt"}
    fingerprint = action_fingerprint("workspace", "write", params)
    pending = await service.invoke(request_for(principal, params))
    approval_id = pending.result["approval_id"]
    service.approvals.approve(approval_id)

    outcomes = await asyncio.gather(
        *(
            asyncio.to_thread(
                service.approvals.consume,
                approval_id,
                fingerprint,
                f"inv-{index}",
                principal_id=principal.principal_id,
            )
            for index in range(6)
        )
    )

    assert sum(outcomes) == 1
    assert service.approvals.get(approval_id)["status"] == "consumed"


@pytest.mark.asyncio
async def test_capability_revocation_after_approval_blocks_execution(tmp_path):
    service, principal, store, calls = build(tmp_path)
    params = {"file": "a.txt"}
    fingerprint = action_fingerprint("workspace", "write", params)
    pending = await service.invoke(request_for(principal, params))
    approval_id = pending.result["approval_id"]
    service.approvals.approve(approval_id)
    service.capability_manager.revoke("workspace:write")

    result = await service.invoke(
        request_for(
            principal,
            params,
            key="revoked-after",
            approval=ApprovalReference(approval_id, fingerprint),
        )
    )

    assert result.success is False
    assert result.status.value == "denied"
    assert "workspace:write" in (result.error or "")
    assert calls == []
    assert service.approvals.get(approval_id)["status"] == "approved"  # not burned


@pytest.mark.asyncio
async def test_approval_survives_a_service_restart(tmp_path):
    service, principal, _, _ = build(tmp_path)
    params = {"file": "a.txt"}
    fingerprint = action_fingerprint("workspace", "write", params)
    pending = await service.invoke(request_for(principal, params))
    approval_id = pending.result["approval_id"]
    service.approvals.approve(approval_id)

    # A new process rebuilds its stores from the same durable files.
    restarted, _, _, calls = build(tmp_path)
    result = await restarted.invoke(
        request_for(
            principal,
            params,
            key="after-restart",
            approval=ApprovalReference(approval_id, fingerprint),
        )
    )

    assert result.success is True
    assert calls == [params]
    assert restarted.approvals.get(approval_id)["status"] == "consumed"


@pytest.mark.asyncio
async def test_cross_tenant_cannot_use_another_tenants_approval(tmp_path):
    service, principal, _, calls = build(tmp_path)
    params = {"file": "a.txt"}
    fingerprint = action_fingerprint("workspace", "write", params)
    pending = await service.invoke(request_for(principal, params))
    approval_id = pending.result["approval_id"]
    service.approvals.approve(approval_id)

    intruder = Principal(
        principal_id="mallory",
        capabilities=("workspace:write",),
        workspace_root=tmp_path,
        tenant_id="tenant-b",
    )
    denied = await service.invoke(
        request_for(
            intruder,
            params,
            key="cross-tenant",
            approval=ApprovalReference(approval_id, fingerprint),
        )
    )

    assert denied.success is False
    assert "principal" in (denied.error or "") or "tenant" in (denied.error or "")
    assert calls == []


@pytest.mark.asyncio
async def test_ui_approval_is_bound_to_the_exact_fingerprint(tmp_path, monkeypatch):
    """The approval shown in the dashboard cannot authorize a changed action."""
    from synapse.api.app import app
    from synapse.core.invocation import ApprovalReference

    service, principal, _, _ = build(tmp_path)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service", lambda: service
    )
    from fastapi.testclient import TestClient

    client = TestClient(app)
    pending = await service.invoke(
        request_for(principal, {"file": "approved.txt"})
    )
    approval_id = pending.result["approval_id"]

    view = client.get(f"/api/v1/platform/approvals/{approval_id}").json()["approval"]
    assert view["details"]["summary"]["fingerprint"] == pending.result["fingerprint"]
    assert view["details"]["params"]["file"] == "approved.txt"

    service.approvals.approve(approval_id)
    changed = await service.invoke(
        request_for(
            principal,
            {"file": "changed.txt"},
            key="ui-changed",
            approval=ApprovalReference(approval_id, view["details"]["summary"]["fingerprint"]),
        )
    )
    assert changed.success is False
    assert changed.status.value == "denied"
    assert "parameters" in (changed.error or "")


def _client(monkeypatch, service):
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service", lambda: service
    )
    return TestClient(app)


@pytest.mark.asyncio
async def test_http_approval_list_detail_and_decisions(tmp_path, monkeypatch):
    service, principal, _, _ = build(tmp_path)
    params = {"file": "a.txt", "token": "super-secret"}
    pending = await service.invoke(request_for(principal, params))
    approval_id = pending.result["approval_id"]
    client = _client(monkeypatch, service)

    listing = client.get("/api/v1/platform/approvals?status=pending")
    assert listing.status_code == 200
    item = next(row for row in listing.json()["approvals"] if row["id"] == approval_id)
    assert item["action_key"] == "workspace/write"
    assert item["required_capabilities"] == ["workspace:write"]
    assert item["expires_at"]
    assert item["details"]["params"]["token"] == "<redacted>"

    detail = client.get(f"/api/v1/platform/approvals/{approval_id}")
    assert detail.status_code == 200
    assert detail.json()["approval"]["details"]["params"]["token"] == "<redacted>"

    rejected_id = approval_id
    rejection = client.post(f"/api/v1/platform/approvals/{rejected_id}/reject")
    assert rejection.status_code == 200
    assert rejection.json()["approval"]["status"] == "rejected"
    assert rejection.json()["approval"]["decided_by"] == "local-operator"
    assert client.post(
        f"/api/v1/platform/approvals/{rejected_id}/approve"
    ).status_code == 409

    second = await service.invoke(request_for(principal, {"file": "b.txt"}))
    second_id = second.result["approval_id"]
    approval = client.post(f"/api/v1/platform/approvals/{second_id}/approve")
    assert approval.status_code == 200
    assert approval.json()["approval"]["status"] == "approved"

    fingerprint = action_fingerprint("workspace", "write", {"file": "b.txt"})
    executed = await service.invoke(
        request_for(
            principal,
            {"file": "b.txt"},
            key="http-approval",
            approval=ApprovalReference(second_id, fingerprint),
        )
    )
    assert executed.success is True

    after = client.get(f"/api/v1/platform/approvals/{second_id}")
    assert after.json()["approval"]["invocation_status"] == "success"
    assert "approval_consumed" in [
        event["event"] for event in after.json()["approval"]["events"]
    ]
