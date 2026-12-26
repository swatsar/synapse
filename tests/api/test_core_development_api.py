"""HTTP tests for core agent profiles, replication and self-development."""

from __future__ import annotations

import hashlib

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.experience import ExperienceRecord, ExperienceStore
from synapse.neural_core.config import CoreConfig
from synapse.neural_core.growth import CoreTrainConfig, train_core
from synapse.neural_core.registry import CoreRegistry
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

pytestmark = pytest.mark.api

_TINY = CoreConfig(
    dim=16,
    layers=2,
    heads=2,
    max_seq_len=32,
    experts=2,
    expert_hidden=24,
    top_k=1,
)


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    manager = CapabilityManager()
    for capability in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(capability)
    workspace_store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(workspace_store),
    )
    register_platform_actions(service)
    monkeypatch.setattr("synapse.api.invocation_service.get_invocation_service", lambda: service)
    return TestClient(app), service, manager


def _seed_candidate(tmp_path):
    store = ExperienceStore(tmp_path / ".synapse" / "experience.sqlite3")
    for index in range(8):
        store.append(
            ExperienceRecord(
                task_id=f"api-dev-{index}",
                objective=f"Explain feature {index}",
                provider="opencode" if index % 2 == 0 else "local_transformers",
                model="opencode/teacher" if index % 2 == 0 else "local/qwen",
                execution_success=True,
                verifier_passed=True,
                verifier_status="passed",
                eligibility="eligible",
                feedback={
                    "training_text": (
                        f"User: Explain feature {index}\n"
                        f"Assistant: Feature {index} uses the single gate."
                    )
                },
                provenance={"source": "http_task"},
                created_at=f"2026-12-25T04:0{index}:00+00:00",
            )
        )
    try:
        result = train_core(
            tmp_path,
            store,
            owner_approved=True,
            model_config=_TINY,
            train_config=CoreTrainConfig(
                steps=2,
                batch_size=2,
                learning_rate=5e-3,
                seed=7,
                max_examples=16,
                max_value_examples=8,
                min_training_examples=2,
                min_validation_examples=1,
            ),
        )
    finally:
        store.close()
    assert result["status"] == "completed", result
    return result["version_id"]


def test_core_agent_api_routes_are_gated_read_only_and_idempotent(tmp_path, monkeypatch):
    client, _, manager = _client(tmp_path, monkeypatch)
    base = "/api/v1/neural-core"
    agents_db = tmp_path / ".synapse" / "neural_core" / "agents.sqlite3"
    empty = client.get(f"{base}/agents")
    assert empty.status_code == 200
    assert empty.json()["total"] == 0
    assert not agents_db.exists()
    assert client.get(f"{base}/agents/ca_missing").status_code == 404
    assert client.get(f"{base}/agents", params={"status": "unknown"}).status_code == 400

    body = {
        "name": "core_self_developer",
        "role": "self_development",
        "description": "Declarative core agent",
        "allowed_capabilities": ["model:train", "cognition:write"],
        "config": {"candidate_version": "core_v1"},
        "metadata": {"provenance": "core"},
    }
    manager.revoke("agent:lifecycle")
    try:
        denied = client.post(f"{base}/agents", json=body)
        assert denied.status_code == 403
        assert "agent:lifecycle" in str(denied.json()["detail"]["error"])
    finally:
        manager.grant("agent:lifecycle")

    created = client.post(
        f"{base}/agents",
        json=body,
        headers={"Idempotency-Key": "core-agent-create-1"},
    )
    assert created.status_code == 200, created.text
    payload = created.json()
    agent = payload["agent"]
    agent_id = agent["agent_id"]
    assert agent["status"] == "active"
    assert payload["invocation_receipt"]["action_type"] == "core_agent"
    assert payload["invocation_receipt"]["action_name"] == "create"
    replay = client.post(
        f"{base}/agents",
        json=body,
        headers={"Idempotency-Key": "core-agent-create-1"},
    )
    assert replay.status_code == 200
    assert replay.json()["invocation_receipt"]["duplicate"] is True
    assert replay.json()["agent"]["agent_id"] == agent_id

    listed = client.get(f"{base}/agents").json()
    assert listed["total"] == 1
    assert client.get(f"{base}/agents/{agent_id}").json()["agent"]["agent_id"] == agent_id
    events = client.get(f"{base}/agents/{agent_id}/events").json()
    assert events["count"] == 1
    assert events["events"][0]["event_type"] == "agent_created"

    managed = client.post(
        f"{base}/agents/{agent_id}/manage",
        json={"action": "disable", "note": "pause"},
    )
    assert managed.status_code == 200, managed.text
    assert managed.json()["agent"]["status"] == "disabled"
    assert managed.json()["invocation_receipt"]["action_name"] == "manage"
    replicated = client.post(
        f"{base}/agents/{agent_id}/replicate",
        json={"name": "core developer replica"},
    )
    assert replicated.status_code == 200, replicated.text
    replica = replicated.json()["agent"]
    assert replica["replicated_from"] == agent_id
    assert replica["generation"] == 1
    assert replicated.json()["invocation_receipt"]["action_name"] == "replicate"
    assert client.get(f"{base}/agents").json()["total"] == 2
    replica_events = client.get(f"{base}/agents/{replica['agent_id']}/events").json()
    assert replica_events["events"][0]["event_type"] == "agent_replicated"
    bad = client.post(
        f"{base}/agents",
        json={**body, "metadata": {"api_key": "hidden"}},
    )
    assert bad.status_code == 400


def test_core_replicate_and_self_develop_api_require_approval(tmp_path, monkeypatch):
    pytest.importorskip("torch")
    first_id = _seed_candidate(tmp_path)
    client, service, manager = _client(tmp_path, monkeypatch)
    base = "/api/v1/neural-core"
    registry = CoreRegistry(tmp_path)
    parent_hash = hashlib.sha256(registry.checkpoint_path(first_id).read_bytes()).hexdigest()

    manager.revoke("replication:export")
    try:
        denied = client.post(f"{base}/replicate")
        assert denied.status_code == 403
        assert "replication:export" in str(denied.json()["detail"]["error"])
    finally:
        manager.grant("replication:export")

    pending = client.post(
        f"{base}/replicate",
        params={"version_id": first_id, "note": "explicit replication"},
        headers={"Idempotency-Key": "core-replicate-1"},
    )
    assert pending.status_code == 403
    detail = pending.json()["detail"]
    assert detail["status"] == "approval_required"
    approval = detail["approval_id"]
    assert service.approvals.approve(approval) is not None
    replicated = client.post(
        f"{base}/replicate",
        params={
            "version_id": first_id,
            "note": "explicit replication",
            "approval_id": approval,
        },
        headers={"Idempotency-Key": "core-replicate-1"},
    )
    assert replicated.status_code == 200, replicated.text
    result = replicated.json()["result"]
    assert result["exact_copy"] is True
    assert result["replicated_from"] == first_id
    assert result["checkpoint_sha256"] == parent_hash
    assert result["activated"] is False and result["promoted"] is False
    assert replicated.json()["invocation_receipt"]["action_name"] == "replicate"
    core_replica_id = result["version_id"]
    assert (
        hashlib.sha256(registry.checkpoint_path(first_id).read_bytes()).hexdigest() == parent_hash
    )
    assert len(registry.list_versions()) == 2
    replay = client.post(
        f"{base}/replicate",
        params={
            "version_id": first_id,
            "note": "explicit replication",
            "approval_id": approval,
        },
        headers={"Idempotency-Key": "core-replicate-1"},
    )
    assert replay.status_code == 200
    assert replay.json()["invocation_receipt"]["duplicate"] is True
    assert len(registry.list_versions()) == 2

    manager.revoke("model:train")
    try:
        denied = client.post(f"{base}/self-develop")
        assert denied.status_code == 403
        assert "model:train" in str(denied.json()["detail"]["error"])
    finally:
        manager.grant("model:train")

    params = {"steps": 1, "max_examples": 8, "learning_rate": 0.003}
    pending = client.post(
        f"{base}/self-develop",
        params=params,
        headers={"Idempotency-Key": "core-self-develop-1"},
    )
    assert pending.status_code == 403, pending.text
    detail = pending.json()["detail"]
    assert detail["status"] == "approval_required"
    approval = detail["approval_id"]
    assert service.approvals.approve(approval) is not None
    developed = client.post(
        f"{base}/self-develop",
        params={**params, "approval_id": approval},
        headers={"Idempotency-Key": "core-self-develop-1"},
    )
    assert developed.status_code == 200, developed.text
    payload = developed.json()
    result = payload["result"]
    details = result["self_development"]
    assert result["status"] == "completed"
    assert result["self_developed"] is True
    assert result["activated"] is False and result["promoted"] is False
    assert details["owner_approved"] is True
    assert details["had_previous_candidate"] is True
    assert details["base_version"] == core_replica_id
    assert details["weight_update"]["weights_changed"] is True
    assert details["agent_profile_created"] is True
    assert details["agent_profile_replicated"] is True
    assert details["core_replication"]["exact_copy"] is True
    assert details["activated"] is False and details["promoted"] is False
    assert details["changes_active_weights"] is False
    assert details["in_place_edit"] is False
    assert payload["invocation_receipt"]["action_name"] == "self_develop"
    assert payload["invocation_receipt"]["action_type"] == "neural_core"
    agents = client.get(f"{base}/agents").json()
    assert agents["total"] == 2
    assert any(item["replicated_from"] == details["agent_profile_id"] for item in agents["agents"])
    assert len(registry.list_versions()) == 4
    assert registry.status()["activation_pointer"] is None
    assert registry.status()["activated"] is False
    replay = client.post(
        f"{base}/self-develop",
        params={**params, "approval_id": approval},
        headers={"Idempotency-Key": "core-self-develop-1"},
    )
    assert replay.status_code == 200
    assert replay.json()["invocation_receipt"]["duplicate"] is True
    assert len(registry.list_versions()) == 4
