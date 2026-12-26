"""P1.9 real subject-learning E2E through the existing gated stack."""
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
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

pytestmark = pytest.mark.integration
_MODEL = Path(__file__).resolve().parents[2] / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"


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
    return service, store


def approve(client, service, response):
    detail = response.json()["detail"]
    assert detail["requires_approval"] is True
    approval_id = detail["approval_id"]
    assert service.approvals.approve(approval_id) is not None
    return approval_id


def test_goal_and_plan_workflow(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service, store = build(workspace)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service",
        lambda *a, **k: service,
    )
    app.state.rate_limiter.reset()
    client = TestClient(app)
    created = client.post("/api/v1/platform/learning/goal", json={
        "request": "Synapse, изучи математику за 5 класс, начни с обыкновенных дробей",
        "budget_usd": 1.0,
    })
    assert created.status_code == 200, created.text
    goal = created.json()
    assert goal["contract"]["topic"] == "ordinary_fractions"
    goal_id = goal["goal_id"]

    plan = client.post("/api/v1/platform/learning/plan", json={"goal_id": goal_id})
    assert plan.status_code == 200, plan.text
    assert len(plan.json()["curriculum"]) >= 3
    assert plan.json()["sources"][0]["verified"] is False

    corpus = client.post("/api/v1/platform/learning/corpus", json={"goal_id": goal_id, "count": 12})
    assert corpus.status_code == 200, corpus.text
    assert corpus.json()["quality"]["duplicates"] == 0
    stored = store.get_learning_goal(goal_id, "local:api-operator")
    assert stored["status"] == "corpus_verified"
    assert stored["progress"] > 0

    status = client.post("/api/v1/platform/learning/status", json={"goal_id": goal_id})
    assert status.status_code == 200
    assert status.json()["evidence"]


def test_real_subject_training(tmp_path, monkeypatch):
    if os.getenv("SYNAPSE_AUTONOMOUS_TRAIN") != "1":
        pytest.skip("set SYNAPSE_AUTONOMOUS_TRAIN=1 to run real subject training")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("checkpoint unavailable")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    service, store = build(workspace)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service",
        lambda *a, **k: service,
    )
    app.state.rate_limiter.reset()
    client = TestClient(app)
    goal = client.post("/api/v1/platform/learning/goal", json={
        "request": "изучи дроби 5 класс",
    }).json()["goal_id"]
    pending_source = client.post("/api/v1/platform/learning/sources", json={"goal_id": goal})
    source_approval = approve(client, service, pending_source)
    source_result = client.post(
        "/api/v1/platform/learning/sources", json={"goal_id": goal},
        params={"approval_id": source_approval},
    )
    assert source_result.status_code == 200, source_result.text
    assert source_result.json()["source"]["verification"]["verified"] is True
    corpus_result = client.post(
        "/api/v1/platform/learning/corpus", json={"goal_id": goal, "count": 20}
    )
    assert corpus_result.status_code == 200, corpus_result.text
    body = {"goal_id": goal, "base_model": str(_MODEL), "steps": 1}
    pending = client.post("/api/v1/platform/learning/train", json=body)
    approval_id = approve(client, service, pending)
    result = client.post(
        "/api/v1/platform/learning/train", json=body,
        params={"approval_id": approval_id},
    )
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload["status"] == "training_completed"
    assert payload["weight_update"]
    adapter_id = payload["adapter_id"]
    adapter = store.get_personal_adapter(adapter_id, "local:api-operator")
    assert adapter is not None
    assert Path(adapter["artifact"]["adapter_path"], "adapter_model.safetensors").is_file()
    stored = store.get_learning_goal(goal, "local:api-operator")
    assert stored["status"] == "training_completed"
    assert any(item["stage"] == "training" for item in stored["evidence"])
