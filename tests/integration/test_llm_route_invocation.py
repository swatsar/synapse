"""D1: metered LLM execution goes through the invocation gate.

The HTTP route, InvocationService, approval/ledger stores and capability
manager are real. The provider is a controlled local adapter that records
calls; no network provider or API key is used.
"""

from __future__ import annotations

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


class FakeRouter:
    """Local adapter: no network, records exactly what reached the provider."""

    def __init__(self):
        self.calls = []
        self.cost_tier = "free"
        self.refuse_cloud = False

    def route(self, task, requirements=None):
        if self.refuse_cloud and (requirements or {}).get("local_only"):
            if (requirements or {}).get("provider") in {"openai", "anthropic"}:
                from synapse.llm.omnirouter import LocalOnlyViolation

                raise LocalOnlyViolation("cloud provider blocked")
        return SimpleNamespace(
            cost_tier=SimpleNamespace(value=self.cost_tier), to_dict=lambda: {}
        )

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "success": True,
            "content": "local answer",
            "model_used": "llama3.2",
            "provider_used": "ollama",
            "route_decision": {"model": "llama3.2"},
            "usage": {"total_tokens": 3},
            "attempts": [],
            "protocol_version": "1.0",
        }


def build(tmp_path, capabilities=("llm:route",)):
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
    service.omnirouter = FakeRouter()
    register_platform_actions(service)
    return service, service.omnirouter


def client_for(monkeypatch, service):
    monkeypatch.setattr(app.state, "invocation_service", service, raising=False)
    monkeypatch.setattr(app.state, "container", None, raising=False)
    monkeypatch.setattr(app.state, "omnirouter", service.omnirouter, raising=False)
    monkeypatch.setattr(app.state, "operator_capabilities", None, raising=False)
    return TestClient(app)


def post(client, **body):
    return client.post("/api/v1/router/execute", json={"task": "summarise", **body})


def test_llm_execute_requires_the_llm_route_capability(tmp_path, monkeypatch):
    service, router = build(tmp_path, capabilities=("fs:read",))
    client = client_for(monkeypatch, service)

    response = post(client)

    assert response.status_code == 400
    assert "llm:route" in (response.json()["detail"] or "")
    assert router.calls == []


def test_local_replay_does_not_repeat_the_provider_call(tmp_path, monkeypatch):
    service, router = build(tmp_path)
    client = client_for(monkeypatch, service)

    first = post(client, idempotency_key="same-request")
    second = post(client, idempotency_key="same-request")
    third = post(client, idempotency_key="different-request")

    assert first.status_code == second.status_code == third.status_code == 200
    assert first.json()["content"] == "local answer"
    assert first.json()["invocation_receipt"]["local_replay"] is False
    assert second.json()["invocation_receipt"]["local_replay"] is True
    assert second.json()["invocation_receipt"]["duplicate"] is True
    assert len(router.calls) == 2  # one fresh call per distinct key


def test_local_only_policy_cannot_be_overridden_by_the_client(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_LOCAL_ONLY", "1")
    service, router = build(tmp_path)
    router.refuse_cloud = True
    client = client_for(monkeypatch, service)

    response = post(
        client,
        prompt="secret user prompt that must not be echoed",
        requirements={"provider": "openai"},
    )

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert "secret user prompt" not in detail
    assert router.calls == []


def test_cost_tier_cap_blocks_before_any_outbound_call(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_LLM_MAX_COST_TIER", "low")
    service, router = build(tmp_path)
    router.cost_tier = "high"
    client = client_for(monkeypatch, service)

    response = post(client)

    assert response.status_code == 502
    assert "cost budget" in response.json()["detail"]
    assert router.calls == []


def test_client_cannot_smuggle_credentials_into_the_provider_call(tmp_path, monkeypatch):
    service, router = build(tmp_path)
    client = client_for(monkeypatch, service)

    response = post(client, parameters={"api_key": "sk-secret", "temperature": 0.2})

    assert response.status_code == 200
    assert len(router.calls) == 1
    kwargs = router.calls[0]
    assert "api_key" not in kwargs
    assert kwargs["temperature"] == 0.2
    assert not kwargs["requirements"].get("provider")
    assert not kwargs["requirements"].get("api_key")
    # Authorization metadata must never leak into the provider payload.
    assert "principal" not in kwargs
    assert "capabilities" not in kwargs
    assert "tenant" not in kwargs
    assert "sk-secret" not in str(response.json())
    invocation_id = response.json()["invocation_receipt"]["invocation_id"]
    events = service.store.events(invocation_id)
    assert all("sk-secret" not in str(event) for event in events)


def test_capability_revocation_blocks_new_llm_requests(tmp_path, monkeypatch):
    service, router = build(tmp_path)
    manager = service.capability_manager
    client = client_for(monkeypatch, service)
    assert post(client).status_code == 200

    manager.revoke("llm:route")

    denied = post(client)
    assert denied.status_code == 400
    assert "llm:route" in (denied.json()["detail"] or "")
    assert len(router.calls) == 1  # only the call made before revocation


def test_real_router_never_dispatches_to_cloud_under_local_only(
    tmp_path, monkeypatch
):
    from synapse.llm.omnirouter import OmniRouter

    monkeypatch.setenv("SYNAPSE_LOCAL_ONLY", "1")
    service, _ = build(tmp_path)
    real_router = OmniRouter()
    calls = []

    class MustNotConstruct:
        def __init__(self, **_kwargs):  # pragma: no cover - must never run
            raise AssertionError("cloud provider constructed under local-only")

    async def unavailable():
        calls.append("probe")
        real_router._availability["ollama"] = False
        real_router._ollama_models = set()
        return []

    monkeypatch.setattr(real_router, "_probe_ollama", unavailable)
    monkeypatch.setattr("synapse.llm.provider.LiteLLMProvider", MustNotConstruct)
    service.omnirouter = real_router
    client = client_for(monkeypatch, service)

    response = post(
        client,
        prompt="secret prompt that must not be echoed",
        requirements={"provider": "openai"},
    )

    assert response.status_code == 502
    assert "secret prompt" not in response.json()["detail"]
    # No cloud provider was constructed; the explicit cloud requirement was
    # refused before dispatch (the constructor above would have raised).
    assert calls == []
