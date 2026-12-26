"""External agent invocation is authorized, bounded and truthfully reported."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager


class LocalAgentAdapter:
    """Controlled local external-agent adapter; no CLI or network is used."""

    def __init__(self, *, verified=True, delay=0.0):
        self.enabled = True
        self.verified = verified
        self.delay = delay
        self.calls = []

    async def execute(self, request):
        self.calls.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        receipt = {"verified": self.verified, "agent": "local-adapter"}
        return SimpleNamespace(
            success=True, output="local agent output", error=None, receipt=receipt
        )


def build(tmp_path, capabilities=("agent:invoke", "fs:read")):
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
    register_platform_actions(service)
    return service


def client_for(monkeypatch, service):
    monkeypatch.setattr("synapse.api.invocation_service.get_invocation_service", lambda: service)
    return TestClient(app)


def approve_pending(service, action_key):
    rows = [row for row in service.approvals.list("pending") if row["action_key"] == action_key]
    assert rows
    service.approvals.approve(rows[0]["id"])
    return rows[0]["id"]


@pytest.fixture
def adapter(monkeypatch):
    local = LocalAgentAdapter()
    monkeypatch.setattr("synapse.api.platform_actions._get_agent_harness", lambda _agent_id: local)
    return local


def test_external_agent_run_requires_approval_and_delegates_intersection(
    tmp_path, monkeypatch, adapter
):
    service = build(tmp_path)
    client = client_for(monkeypatch, service)
    body = {
        "task": "read the workspace",
        "delegated_capabilities": ["fs:read"],
        "idempotency_key": "agent-run-1",
    }

    pending = client.post("/api/v1/integrations/agents/codex/run", json=body)
    assert pending.status_code == 403
    assert pending.json()["detail"]["requires_approval"] is True
    assert adapter.calls == []

    approval_id = approve_pending(service, "agent/invoke")
    executed = client.post(
        "/api/v1/integrations/agents/codex/run",
        json=body,
        params={"approval_id": approval_id},
    )
    assert executed.status_code == 200, executed.text
    assert executed.json()["output"] == "local agent output"
    assert len(adapter.calls) == 1
    metadata = adapter.calls[0].metadata
    assert metadata["delegated_capabilities"] == ["fs:read"]
    assert metadata["verification_strategy"] == "harness_receipt"

    replay = client.post(
        "/api/v1/integrations/agents/codex/run",
        json=body,
        params={"approval_id": approval_id},
    )
    assert replay.status_code == 200
    assert replay.json()["invocation_receipt"]["duplicate"] is True
    assert len(adapter.calls) == 1


def test_capability_escalation_through_delegation_is_denied(tmp_path, monkeypatch, adapter):
    service = build(tmp_path)
    client = client_for(monkeypatch, service)
    body = {
        "task": "try to escalate",
        "delegated_capabilities": ["fs:write", "device:control"],
    }
    assert client.post("/api/v1/integrations/agents/codex/run", json=body).status_code == 403
    approval_id = approve_pending(service, "agent/invoke")
    result = client.post(
        "/api/v1/integrations/agents/codex/run",
        json=body,
        params={"approval_id": approval_id, "idempotency_key": "escalate-1"},
    )
    assert result.status_code == 403
    assert "escalate" in result.json()["detail"]["error"]
    assert adapter.calls == []


def test_unauthorized_agent_invocation_is_denied_before_the_adapter(tmp_path, monkeypatch, adapter):
    service = build(tmp_path, capabilities=("fs:read",))
    client = client_for(monkeypatch, service)
    result = client.post(
        "/api/v1/integrations/agents/codex/run",
        json={"task": "no permission"},
    )
    assert result.status_code == 403
    assert "agent:invoke" in str(result.json()["detail"]["error"])
    assert adapter.calls == []


def test_unverified_external_result_is_not_reported_as_success(tmp_path, monkeypatch):
    unverified = LocalAgentAdapter(verified=False)
    monkeypatch.setattr("synapse.api.platform_actions._get_agent_harness", lambda _a: unverified)
    service = build(tmp_path)
    client = client_for(monkeypatch, service)
    body = {"task": "do something", "delegated_capabilities": ["fs:read"]}
    assert client.post("/api/v1/integrations/agents/codex/run", json=body).status_code == 403
    approval_id = approve_pending(service, "agent/invoke")
    result = client.post(
        "/api/v1/integrations/agents/codex/run",
        json=body,
        params={"approval_id": approval_id, "idempotency_key": "unverified-1"},
    )
    assert result.status_code == 502
    assert "unverified" in result.json()["detail"]["error"]


def test_agent_invocation_timeout_is_honest(tmp_path, monkeypatch):
    slow = LocalAgentAdapter(delay=0.3)
    monkeypatch.setattr("synapse.api.platform_actions._get_agent_harness", lambda _a: slow)
    service = build(tmp_path)
    client = client_for(monkeypatch, service)
    body = {"task": "slow", "timeout_seconds": 0.05, "delegated_capabilities": ["fs:read"]}
    assert client.post("/api/v1/integrations/agents/codex/run", json=body).status_code == 403
    approval_id = approve_pending(service, "agent/invoke")
    result = client.post(
        "/api/v1/integrations/agents/codex/run",
        json=body,
        params={"approval_id": approval_id, "idempotency_key": "timeout-1"},
    )
    assert result.status_code == 504


def test_connecting_an_agent_is_not_an_execution(tmp_path, monkeypatch, adapter):
    service = build(tmp_path)
    client = client_for(monkeypatch, service)
    monkeypatch.setattr(
        "synapse.integrations.external_agents.sync_agents_to_control_plane",
        lambda: [{"id": "codex"}],
    )
    assert client.post("/api/v1/integrations/agents/codex/connect").status_code == 403
    approval_id = approve_pending(service, "agent/connect")
    result = client.post(
        "/api/v1/integrations/agents/codex/connect",
        params={"approval_id": approval_id, "idempotency_key": "connect-1"},
    )
    assert result.status_code == 200
    assert result.json()["connected"] is True
    assert result.json()["task_executed"] is False
    assert adapter.calls == []


def test_real_cli_harness_receipt_verifies_agent_invocation(tmp_path, monkeypatch):
    import json
    import sys

    from synapse.harnesses import ExternalCliHarness

    class FixtureCliHarness(ExternalCliHarness):
        name = "fixture"
        command = sys.executable

        def build_argv(self, prefix, request, workspace):
            payload = json.dumps({"type": "result", "result": request.prompt})
            return [*prefix, "-c", f"print({payload!r})"]

    monkeypatch.setattr(
        "synapse.api.platform_actions._get_agent_harness",
        lambda _agent_id: FixtureCliHarness(enabled=True, timeout_seconds=5),
    )
    service = build(tmp_path)
    client = client_for(monkeypatch, service)
    body = {
        "task": "real-cli-output",
        "delegated_capabilities": ["fs:read"],
        "idempotency_key": "real-cli-1",
    }
    assert client.post("/api/v1/integrations/agents/codex/run", json=body).status_code == 403
    approval_id = approve_pending(service, "agent/invoke")
    result = client.post(
        "/api/v1/integrations/agents/codex/run",
        json=body,
        params={"approval_id": approval_id},
    )
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload["output"] == "real-cli-output"
    assert payload["receipt"]["verified"] is True
    assert payload["receipt"]["verified_scope"] == "execution_receipt"
    assert payload["receipt"]["protocol_version"] == "1.0"
