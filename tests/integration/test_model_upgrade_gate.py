"""P1.13 upgrade proposal and approval-gated download (no download performed)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import InvocationRequest, Principal
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

pytestmark = pytest.mark.integration


def build(workspace):
    manager = CapabilityManager()
    for cap in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(cap)
    store = WorkspaceStore(workspace / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager, workspace_root=workspace,
        store=SqliteInvocationStore(workspace / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
    )
    register_platform_actions(service)
    return service, store, manager


def test_proposal_endpoint_and_no_approval_download(tmp_path, monkeypatch):
    import asyncio

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service, store, _ = build(workspace)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service",
        lambda *a, **k: service,
    )
    app.state.rate_limiter.reset()
    client = TestClient(app)

    proposal = client.post("/api/v1/platform/learning/upgrade-proposal")
    assert proposal.status_code == 200, proposal.text
    payload = proposal.json()["proposal"]
    assert payload["status"] == "awaiting_owner_approval"
    assert payload["license"] == "apache-2.0"

    pending = client.post(
        "/api/v1/platform/learning/upgrade-download",
        json={"repo": payload["repo"], "revision": payload["revision"]},
    )
    assert pending.status_code == 403, pending.text
    detail = pending.json()["detail"]
    assert detail["requires_approval"] is True
    assert service.approvals.get(detail["approval_id"]) is not None

    # Even a direct invocation with the exact params must not download without
    # a consumed approval.
    principal = Principal(
        principal_id="api-operator", tenant_id="local",
        capabilities=DEFAULT_OPERATOR_CAPABILITIES, workspace_root=workspace,
    )
    result = asyncio.run(service.invoke(InvocationRequest(
        principal=principal, action_type="learning", action_name="upgrade_download",
        params={"repo": payload["repo"], "revision": payload["revision"]},
        idempotency_key="manual-no-approval", workspace_id=str(workspace),
    )))
    assert not result.success
    assert result.requires_approval is True
