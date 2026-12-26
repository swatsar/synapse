"""P1.8 E2E: immediate memory learning, owner isolation, real personal LoRA."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES, operator_principal

pytestmark = pytest.mark.integration
_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"


def build(workspace: Path):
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


@pytest.fixture
def env(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service, store, manager = build(workspace)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service",
        lambda *a, **k: service,
    )
    app.state.rate_limiter.reset()
    return service, store, manager, workspace, TestClient(app)


def approve(client, service, response):
    detail = response.json()["detail"]
    assert detail["requires_approval"] is True
    approval_id = detail["approval_id"]
    assert service.approvals.approve(approval_id) is not None
    return approval_id


def test_immediate_memory_learning_survives_restart_and_can_be_removed(env):
    service, store, manager, workspace, client = env
    saved = client.post("/api/v1/platform/personal-memory", json={
        "memory_id": "pref-1", "memory_type": "semantic",
        "content": "Для Python-проектов предпочитаю type hints, pytest и проверку ошибок",
        "provenance": "user_explicit", "confidence": 1.0,
        "verification_status": "user_confirmed",
    })
    assert saved.status_code == 200, saved.text
    memory_id = saved.json()["memory"]["memory_id"]
    context = client.post("/api/v1/platform/personal-learning/context", json={
        "query": "Python type hints pytest",
    })
    assert context.status_code == 200, context.text
    assert any(
        block["source_id"] == memory_id for block in context.json()["assembly"]["blocks"]
    ), (saved.text, context.text)

    # Restart: new service over the same durable SQLite store.
    service2, store2, _ = build(workspace)
    assert store2.get_personal_memory(memory_id, "local:api-operator") is not None
    corrected = client.patch(f"/api/v1/platform/personal-memory/{memory_id}", json={
        "content": "Для Python-проектов предпочитаю type hints, pytest и detailed error checks",
    })
    assert corrected.status_code == 200, corrected.text
    assert store2.get_personal_memory(memory_id, "local:api-operator") is None  # tombstoned
    replacement_id = corrected.json()["memory"]["memory_id"]
    deleted = client.delete(f"/api/v1/platform/personal-memory/{replacement_id}")
    assert deleted.status_code == 200, deleted.text
    assert all(
        item["memory_id"] not in {memory_id, replacement_id}
        for item in store2.list_personal_memories("local:api-operator")
    )


def test_owner_isolation_for_memory_context_and_datasets(env):
    service, store, manager, workspace, client = env
    alice = "local:alice"
    bob = "local:bob"
    store.create_personal_memory({
        "memory_id": "alice-secret", "owner_id": alice, "tenant_id": "local",
        "workspace_id": str(workspace), "content": "Alice private preference",
        "provenance": "user_explicit", "confidence": 1.0,
    })
    store.create_personal_dataset({
        "dataset_id": "alice-ds", "owner_id": alice, "tenant_id": "local",
        "version": "1", "manifest": {"name": "alice", "digest": "abc"},
    })
    from synapse.api.personal_context import PersonalContextManager
    from synapse.core.invocation import Principal

    manager_ctx = PersonalContextManager(store)
    bob_principal = Principal(
        principal_id="bob", tenant_id="local",
        capabilities=DEFAULT_OPERATOR_CAPABILITIES, workspace_root=workspace,
    )
    bob_ctx = manager_ctx.build_context(principal=bob_principal, workspace_root=str(workspace))
    assembly = manager_ctx.assemble(bob_ctx, query="Alice private preference")
    assert all(block.source_id != "alice-secret" for block in assembly.blocks)
    assert store.get_personal_dataset("alice-ds", bob) is None
    assert store.get_personal_dataset("alice-ds", alice) is not None


def test_real_owner_scoped_lora_training(tmp_path, monkeypatch):
    if os.getenv("SYNAPSE_PERSONAL_TRAIN") != "1":
        pytest.skip("set SYNAPSE_PERSONAL_TRAIN=1 to run real personal LoRA training")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("checkpoint unavailable")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service, store, manager = build(workspace)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service",
        lambda *a, **k: service,
    )
    app.state.rate_limiter.reset()
    client = TestClient(app)
    examples = [
        {"example_id": "e1", "objective": "Повтори: Synapse", "response": "Synapse",
         "source": "user", "consent": "explicit_owner_consent", "verified": True},
        {"example_id": "e2", "objective": "Напиши OK", "response": "OK",
         "source": "user", "consent": "explicit_owner_consent", "verified": True},
        {"example_id": "e3", "objective": "Столица России?", "response": "Москва",
         "source": "user", "consent": "explicit_owner_consent",
         "verified": True, "split": "holdout"},
    ]
    created = client.post("/api/v1/platform/personal-learning/dataset", json={
        "dataset_id": "my-dataset", "name": "my-python-preferences", "examples": examples,
    })
    assert created.status_code == 200, created.text
    train_body = {"dataset_id": "my-dataset", "base_model": str(_MODEL), "steps": 1, "max_length": 64}
    pending = client.post("/api/v1/platform/personal-learning/train", json=train_body)
    approval_id = approve(client, service, pending)
    result = client.post(
        "/api/v1/platform/personal-learning/train", json=train_body,
        params={"approval_id": approval_id},
    )
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload["status"] == "training_completed"
    assert payload["weight_update"]["trainable_parameters"] > 0
    adapter_id = payload["adapter_id"]
    adapter = store.get_personal_adapter(adapter_id, "local:api-operator")
    assert adapter is not None
    assert Path(adapter["artifact"]["adapter_path"], "adapter_model.safetensors").is_file()

    adapters = client.get("/api/v1/platform/personal-learning/adapters")
    assert adapters.status_code == 200
    assert adapters.json()["adapters"][0]["adapter_id"] == adapter_id

    if adapter["status"] == "personal_release_eligible":
        pending = client.post(
            "/api/v1/platform/personal-learning/activate",
            json={"adapter_id": adapter_id, "base_model": str(_MODEL)},
        )
        approval_id = approve(client, service, pending)
        activated = client.post(
            "/api/v1/platform/personal-learning/activate",
            json={"adapter_id": adapter_id, "base_model": str(_MODEL)},
            params={"approval_id": approval_id},
        )
        assert activated.status_code == 200, activated.text
        pending = client.post("/api/v1/platform/personal-learning/rollback")
        approval_id = approve(client, service, pending)
        rolled = client.post(
            "/api/v1/platform/personal-learning/rollback",
            params={"approval_id": approval_id},
        )
        assert rolled.status_code == 200, rolled.text
