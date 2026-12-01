"""D3: agent lifecycle actions are approved, audited and truthful."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from synapse.api.agent_lifecycle import AgentLifecycleController
from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import (
    ApprovalReference,
    InvocationRequest,
    Principal,
    action_fingerprint,
)
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager


class _Component:
    def __init__(self, name):
        self.name = name
        self.max_retries = 1
        self.timeout = 30

    async def create_plan(self, *_args, **_kwargs):  # planner
        return None

    async def evaluate(self, *_args, **_kwargs):  # critic
        return {}

    async def execute(self, *_args, **_kwargs):  # developer
        return {}


class _Learning:
    def __init__(self, developer):
        self.developer = developer


def build(tmp_path, capabilities=("agent:lifecycle",)):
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
    controller = AgentLifecycleController(store)
    service.agent_lifecycle = controller
    runtime = SimpleNamespace(
        planner=_Component("planner"),
        critic=_Component("critic"),
        learning_engine=_Learning(_Component("developer")),
        security_manager=_Component("guardian"),
    )
    controller.bind_orchestrator(runtime)
    register_platform_actions(service)
    principal = Principal(
        principal_id="api-operator",
        capabilities=tuple(capabilities),
        workspace_root=tmp_path,
    )
    return service, controller, runtime, principal, store


async def approved(service, principal, operation, params):
    pending = await service.invoke(
        InvocationRequest(
            principal=principal, action_type="agent", action_name=operation, params=params
        )
    )
    assert pending.requires_approval is True, pending.error
    approval_id = pending.result["approval_id"]
    service.approvals.approve(approval_id)
    return ApprovalReference(
        approval_id=approval_id,
        fingerprint=action_fingerprint("agent", operation, params),
    )


def req(principal, operation, params, *, approval=None, key=None):
    return InvocationRequest(
        principal=principal,
        action_type="agent",
        action_name=operation,
        params=params,
        approval=approval,
        idempotency_key=key,
    )


@pytest.mark.asyncio
async def test_start_requires_approval_and_reports_no_spawned_process(tmp_path):
    service, controller, _, principal, _ = build(tmp_path)
    params = {"agent_id": "planner"}
    unapproved = await service.invoke(req(principal, "start", params))
    assert unapproved.requires_approval is True
    assert controller.components()["planner"]["status"] == "embedded"

    reference = await approved(service, principal, "start", params)
    result = await service.invoke(req(principal, "start", params, approval=reference))

    assert result.success is True
    assert result.result["process_spawned"] is False
    assert result.result["evidence"] == "create_plan"
    state = controller.components()["planner"]
    assert state["status"] == "started"
    assert state["registered"] is True
    assert state["initialized"] is True
    assert state["enabled"] is True
    assert state["running"] is True
    assert state["os_process_spawned"] is False
    assert controller.is_enabled("planner") is True


@pytest.mark.asyncio
async def test_repeated_start_with_the_same_key_is_a_local_replay(tmp_path):
    service, controller, _, principal, _ = build(tmp_path)
    params = {"agent_id": "planner"}
    reference = await approved(service, principal, "start", params)

    first = await service.invoke(
        req(principal, "start", params, approval=reference, key="start-1")
    )
    replay = await service.invoke(
        req(principal, "start", params, approval=reference, key="start-1")
    )

    assert first.success is True and replay.success is True
    assert replay.duplicate is True
    assert controller.components()["planner"]["status"] == "started"


@pytest.mark.asyncio
async def test_stop_is_available_without_approval_and_disables_the_component(tmp_path):
    service, controller, _, principal, _ = build(tmp_path)
    params = {"agent_id": "critic"}
    reference = await approved(service, principal, "start", params)
    await service.invoke(req(principal, "start", params, approval=reference))

    stopped = await service.invoke(req(principal, "stop", params))
    again = await service.invoke(req(principal, "stop", params))

    assert stopped.success is True and stopped.requires_approval is False
    assert again.success is True and again.result["already_stopped"] is True
    assert controller.is_enabled("critic") is False


@pytest.mark.asyncio
async def test_unauthorized_stop_cannot_change_state(tmp_path):
    service, controller, _, principal, _ = build(tmp_path)
    params = {"agent_id": "planner"}
    reference = await approved(service, principal, "start", params)
    await service.invoke(req(principal, "start", params, approval=reference))

    unprivileged = Principal(
        principal_id="intruder", capabilities=(), workspace_root=tmp_path
    )
    denied = await service.invoke(req(unprivileged, "stop", params))

    assert denied.status.value == "denied"
    assert controller.is_enabled("planner") is True


@pytest.mark.asyncio
async def test_config_update_requires_approval_and_changes_real_config(tmp_path):
    service, controller, runtime, principal, _ = build(tmp_path)
    params = {
        "agent_id": "planner",
        "config": {"max_retries": 5, "timeout": 90},
    }
    assert runtime.planner.max_retries == 1

    reference = await approved(service, principal, "update_config", params)
    result = await service.invoke(
        req(principal, "update_config", params, approval=reference)
    )

    assert result.success is True
    assert runtime.planner.max_retries == 5
    assert runtime.planner.timeout == 90
    assert controller.components()["planner"]["config"]["max_retries"] == 5


@pytest.mark.asyncio
async def test_start_without_a_live_implementation_is_not_reported_as_success(tmp_path):
    service, controller, runtime, principal, _ = build(tmp_path)
    runtime.planner = None
    params = {"agent_id": "planner"}

    reference = await approved(service, principal, "start", params)
    result = await service.invoke(
        req(principal, "start", params, approval=reference)
    )

    assert result.success is False
    assert "implementation" in (result.error or "")
    assert controller.is_enabled("planner") is True  # no state transition happened


@pytest.mark.asyncio
async def test_orchestrator_honours_the_persisted_component_state(tmp_path):
    from synapse.core.determinism import DeterministicIDGenerator, DeterministicSeedManager
    from synapse.core.orchestrator import Orchestrator

    service, controller, runtime, principal, _ = build(tmp_path)
    orchestrator = Orchestrator(
        seed_manager=DeterministicSeedManager(),
        id_generator=DeterministicIDGenerator(),
        planner=runtime.planner,
        critic=runtime.critic,
    )
    controller.bind_orchestrator(orchestrator)

    assert orchestrator._agent_enabled("planner") is True
    stop = await service.invoke(req(principal, "stop", {"agent_id": "planner"}))
    assert stop.success is True
    assert orchestrator._agent_enabled("planner") is False


def test_http_agent_lifecycle_uses_the_approval_gate(tmp_path, monkeypatch):
    service, controller, runtime, principal, store = build(tmp_path)
    monkeypatch.setattr(app.state, "invocation_service", service, raising=False)
    monkeypatch.setattr(app.state, "container", None, raising=False)
    monkeypatch.setattr(app.state, "orchestrator", runtime, raising=False)
    client = TestClient(app)

    pending = client.post("/api/v1/agents/planner/start")
    assert pending.status_code == 403
    assert pending.json()["detail"]["requires_approval"] is True

    approval_id = next(
        row["id"] for row in service.approvals.list("pending")
        if row["action_key"] == "agent/start"
    )
    service.approvals.approve(approval_id)
    started = client.post(
        "/api/v1/agents/planner/start",
        params={"approval_id": approval_id},
        headers={"Idempotency-Key": "http-start"},
    )
    assert started.status_code == 200, started.text
    assert started.json()["process_spawned"] is False
    assert controller.components()["planner"]["status"] == "started"

    stopped = client.post(
        "/api/v1/agents/planner/stop",
        headers={"Idempotency-Key": "http-stop"},
    )
    assert stopped.status_code == 200
    assert controller.is_enabled("planner") is False
