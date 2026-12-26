"""Real coding workflow E2E: find → propose → approve → apply → test → verify."""
from __future__ import annotations

import gc
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.checkpoint import CheckpointManager
from synapse.core.checkpoint_store import SqliteCheckpointStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.integrations.codex_engine import CodexEngine
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

pytestmark = pytest.mark.integration
OWNER = "local:api-operator"


def make_repo(workspace: Path) -> Path:
    repo = workspace / "repo"
    repo.mkdir(parents=True)
    (repo / "calculator.py").write_text(
        "def add(a, b):\n    return a - b\n", encoding="utf-8"
    )
    (repo / "test_calculator.py").write_text(
        "from calculator import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    return repo


def build(workspace: Path):
    manager = CapabilityManager()
    for cap in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(cap)
    store = WorkspaceStore(workspace / "workspace.sqlite3")
    checkpoints = CheckpointManager(
        store=SqliteCheckpointStore(workspace / "checkpoints.sqlite3")
    )
    service = InvocationService(
        capability_manager=manager, workspace_root=workspace,
        store=SqliteInvocationStore(workspace / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store), checkpoint_manager=checkpoints,
    )
    register_platform_actions(service)
    return service, store, checkpoints


@pytest.fixture
def standalone_workspace():
    # An in-checkout pytest basetemp would inherit the developer's Git status.
    with TemporaryDirectory(prefix="synapse-coding-") as directory:
        yield Path(directory)
        # Release cyclic sqlite3 connections before Windows removes the workspace.
        gc.collect()


@pytest.fixture
def env(standalone_workspace, monkeypatch):
    workspace = standalone_workspace
    repo = make_repo(workspace)
    service, store, checkpoints = build(workspace)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service", lambda: service
    )
    # Test hygiene: the global HTTP rate-limiter is process-wide; reset it so
    # this HTTP-heavy workflow cannot exhaust later tests' budget.
    app.state.rate_limiter.reset()
    codex = CodexEngine(workspace)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_codex_engine", lambda: codex
    )
    monkeypatch.setattr(
        "synapse.integrations.codex_engine.get_codex_engine",
        lambda *args, **kwargs: codex,
    )
    return service, store, checkpoints, workspace, repo, TestClient(app)


def approve(client, service, response):
    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail.get("requires_approval") is True
    assert detail.get("fingerprint")
    approval_id = detail["approval_id"]
    assert service.approvals.approve(approval_id) is not None
    return approval_id


def test_model_generated_patch_e2e(env):
    """Same workflow, but the patch comes from a controlled model adapter."""
    import json

    service, store, checkpoints, workspace, repo, client = env
    analysis = client.post(
        "/api/v1/platform/project/analyze", json={"target_dir": str(repo)},
        headers={"Idempotency-Key": "model-e2e-analysis"},
    ).json()["analysis_id"]
    task_id = client.post(
        "/api/v1/platform/coding/plan-fix", json={"analysis_id": analysis}
    ).json()["task_id"]

    updated = (repo / "calculator.py").read_text(encoding="utf-8").replace("a - b", "a + b")

    class ControlledRouter:
        async def execute(self, **kwargs):
            return {
                "success": True,
                "content": json.dumps({
                    "changes": [{"path": "calculator.py", "updated_content": updated}],
                    "expected_effects": ["add returns the sum"],
                    "justification": ["source-grounded model proposal"],
                    "acceptance_criteria": ["pytest passes"],
                }),
                "model_used": "controlled-local-adapter",
                "provider_used": "local_transformers",
            }

    service.omnirouter = ControlledRouter()
    proposed = client.post(
        "/api/v1/platform/coding/propose-model-patch", json={"task_id": task_id}
    )
    assert proposed.status_code == 200, proposed.text
    proposal = proposed.json()["proposal"]
    assert proposal["source"].startswith("model_generated:")
    assert "return a - b" in (repo / "calculator.py").read_text(encoding="utf-8")

    patches = {
        "patches": [
            {"file_path": item["path"], "updated_content": item["updated_content"]}
            for item in proposal["changes"]
        ],
        "idempotency_key": "model-e2e-patch",
        "coding_task_id": task_id,
    }
    pending = client.post("/api/v1/platform/patches/apply", json=patches)
    approval_id = approve(client, service, pending)
    applied = client.post(
        "/api/v1/platform/patches/apply", json={**patches, "approval_id": approval_id}
    )
    assert applied.status_code == 200, applied.text
    assert "return a + b" in (repo / "calculator.py").read_text(encoding="utf-8")

    test_body = {"task_id": task_id, "mode": "trusted_local", "trusted_local": True}
    pending_tests = client.post("/api/v1/platform/coding/run-tests", json=test_body)
    test_approval = approve(client, service, pending_tests)
    executed = client.post(
        "/api/v1/platform/coding/run-tests", json=test_body,
        params={"approval_id": test_approval},
    )
    assert executed.status_code == 200, executed.text
    assert executed.json()["test_evidence"]["status"] == "passed"

    verified = client.post("/api/v1/platform/coding/verify-fix", json={"task_id": task_id})
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "verified"
    assert store.get_personal_goal(verified.json()["goal_id"], OWNER)["status"] == "completed"


def test_full_coding_workflow(env):
    service, store, checkpoints, workspace, repo, client = env

    analysis = client.post(
        "/api/v1/platform/project/analyze",
        json={"target_dir": str(repo)},
        headers={"Idempotency-Key": "coding-analysis"},
    )
    assert analysis.status_code == 200, analysis.text
    analysis_id = analysis.json()["analysis_id"]

    planned = client.post(
        "/api/v1/platform/coding/plan-fix", json={"analysis_id": analysis_id}
    )
    assert planned.status_code == 200, planned.text
    plan = planned.json()
    assert plan["status"] == "planned"
    task_id = plan["task_id"]
    goal_id = plan["goal_id"]
    assert plan["issues"][0]["verification_status"] == "heuristic_not_reproduced"

    proposed = client.post(
        "/api/v1/platform/coding/propose-patch", json={"task_id": task_id}
    )
    assert proposed.status_code == 200, proposed.text
    proposal = proposed.json()["proposal"]
    assert proposal["fingerprint"]
    change = proposal["changes"][0]
    assert change["path"] == "repo/calculator.py"
    assert change["preimage_digest"] == hashlib.sha256(
        b"def add(a, b):\n    return a - b\n"
    ).hexdigest()
    assert "-    return a - b" in change["unified_diff"]
    assert "+    return a + b" in change["unified_diff"]

    patches = {
        "patches": [
            {"file_path": item["path"], "updated_content": item["updated_content"]}
            for item in proposal["changes"]
        ],
        "idempotency_key": "coding-patch",
    }
    pending = client.post("/api/v1/platform/patches/apply", json=patches)
    approval_id = approve(client, service, pending)
    applied = client.post(
        "/api/v1/platform/patches/apply", json={**patches, "approval_id": approval_id}
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["success"] is True
    assert "return a + b" in (repo / "calculator.py").read_text(encoding="utf-8")
    checkpoint_id = applied.json()["invocation_receipt"]["checkpoint_id"]
    checkpoint = checkpoints.get_checkpoint(__import__("uuid").UUID(checkpoint_id))
    assert checkpoint.state["artifact_manifest"][0]["content"].replace("\r\n", "\n") == (
        "def add(a, b):\n    return a - b\n"
    )

    no_consent = {"task_id": task_id, "mode": "trusted_local"}
    pending_no_consent = client.post(
        "/api/v1/platform/coding/run-tests", json=no_consent
    )
    no_consent_approval = approve(client, service, pending_no_consent)
    blocked = client.post(
        "/api/v1/platform/coding/run-tests",
        json=no_consent,
        params={"approval_id": no_consent_approval},
    )
    assert blocked.status_code == 400, blocked.text
    assert blocked.json()["detail"]["error"] == "Executor reported blocked"
    assert "test_evidence" not in store.get_coding_task(task_id)["artifact"]

    test_body = {"task_id": task_id, "mode": "trusted_local", "trusted_local": True}
    pending_tests = client.post("/api/v1/platform/coding/run-tests", json=test_body)
    test_approval = approve(client, service, pending_tests)
    executed = client.post(
        "/api/v1/platform/coding/run-tests",
        json=test_body,
        params={"approval_id": test_approval},
    )
    assert executed.status_code == 200, executed.text
    evidence = executed.json()["test_evidence"]
    assert evidence["status"] == "passed"
    assert evidence["exit_code"] == 0
    assert evidence["execution_mode"] == "trusted_local"
    assert evidence["production_isolation"] is False

    verified = client.post("/api/v1/platform/coding/verify-fix", json={"task_id": task_id})
    assert verified.status_code == 200, verified.text
    result = verified.json()
    assert result["status"] == "verified"
    assert result["stages"]["applied"] is True
    assert result["stages"]["tested"] is True
    assert result["goal_updated"] and result["memory_written"]

    goal = store.get_personal_goal(goal_id, OWNER)
    assert goal["status"] == "completed"
    assert goal["progress"] == 1.0

    tasks = client.get("/api/v1/platform/coding/tasks")
    assert tasks.status_code == 200
    assert tasks.json()["tasks"][0]["stage"] == "verified"

    # Restart: same idempotency key must not apply a patch twice or duplicate memory.
    service2, store2, _ = build(workspace)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service",
        lambda *args, **kwargs: service2,
    )
    client2 = TestClient(app)
    replay = client2.post(
        "/api/v1/platform/coding/verify-fix", json={"task_id": task_id}
    )
    monkeypatch.undo()
    assert replay.status_code == 200, replay.text
    assert replay.json()["invocation_receipt"]["duplicate"] is True
    assert len(store2.list_personal_memories(OWNER, )) == len(
        store.list_personal_memories(OWNER)
    )
    assert "return a + b" in (repo / "calculator.py").read_text(encoding="utf-8")
