"""P1.5: dirty-worktree-safe transfer and approval resume."""
from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import (
    ApprovalReference, InvocationRequest, Principal, action_fingerprint,
)
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

pytestmark = pytest.mark.integration
OWNER = "local:api-operator"


def repo_with_bug(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@invalid"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=path, check=True)
    (path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (path / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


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


def principal(workspace: Path):
    return Principal(
        principal_id="api-operator", tenant_id="local",
        capabilities=DEFAULT_OPERATOR_CAPABILITIES, workspace_root=workspace,
    )


def setup_task(workspace, repo, service):
    import asyncio

    p = principal(workspace)
    analysis = asyncio.run(service.invoke(InvocationRequest(
        principal=p, action_type="project", action_name="analyze",
        params={"target_dir": str(repo)}, idempotency_key="p15-analysis",
        resource_scope=(str(repo),), workspace_id=str(workspace),
    ))).result["analysis_id"]
    task = asyncio.run(service.invoke(InvocationRequest(
        principal=p, action_type="code", action_name="plan_fix",
        params={"analysis_id": analysis}, workspace_id=str(workspace),
    ))).result["task_id"]
    return p, task


def test_disposable_workspace_preserves_user_changes_and_excludes_secrets(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo = repo_with_bug(workspace / "repo")
    (repo / "my_notes.txt").write_text("user work", encoding="utf-8")
    (repo / ".env").write_text("SECRET=canary", encoding="utf-8")
    service, store, _ = build(workspace)
    p, task = setup_task(workspace, repo, service)

    import asyncio

    result = asyncio.run(service.invoke(InvocationRequest(
        principal=p, action_type="code", action_name="prepare_disposable",
        params={"task_id": task, "include_paths": ["my_notes.txt"]},
        workspace_id=str(workspace),
    )))
    assert result.success, result.error
    payload = result.result
    assert "my_notes.txt" in payload["included_user_paths"]
    copy = Path(payload["path"])
    assert (copy / "calc.py").is_file()
    assert (copy / "my_notes.txt").read_text(encoding="utf-8") == "user work"
    assert not (copy / ".env").exists()
    # Original is untouched.
    assert (repo / ".env").read_text(encoding="utf-8") == "SECRET=canary"
    assert "return a - b" in (repo / "calc.py").read_text(encoding="utf-8")


def test_unknown_include_path_is_denied(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo = repo_with_bug(workspace / "repo")
    service, store, _ = build(workspace)
    p, task = setup_task(workspace, repo, service)
    import asyncio

    result = asyncio.run(service.invoke(InvocationRequest(
        principal=p, action_type="code", action_name="prepare_disposable",
        params={"task_id": task, "include_paths": ["not-a-user-file.py"]},
        workspace_id=str(workspace),
    )))
    assert not result.success
    assert "unknown user paths" in result.error


def test_transfer_detects_live_file_change(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo = repo_with_bug(workspace / "repo")
    service, store, _ = build(workspace)
    p, task = setup_task(workspace, repo, service)
    import asyncio

    prep = asyncio.run(service.invoke(InvocationRequest(
        principal=p, action_type="code", action_name="prepare_disposable",
        params={"task_id": task}, workspace_id=str(workspace),
    )))
    assert prep.success, prep.error
    proposed = asyncio.run(service.invoke(InvocationRequest(
        principal=p, action_type="code", action_name="propose_patch",
        params={"task_id": task}, workspace_id=str(workspace),
    )))
    assert proposed.success, proposed.error
    transfer = asyncio.run(service.invoke(InvocationRequest(
        principal=p, action_type="code", action_name="prepare_transfer",
        params={"task_id": task}, workspace_id=str(workspace),
    )))
    assert transfer.success, transfer.error
    assert transfer.result["verification"]["status"] == "allowed"

    (repo / "calc.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    conflict = asyncio.run(service.invoke(InvocationRequest(
        principal=p, action_type="code", action_name="prepare_transfer",
        params={"task_id": task}, workspace_id=str(workspace),
    )))
    assert not conflict.success
    assert conflict.result["status"] == "conflict"


def test_approval_resume_is_single_use(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    repo = repo_with_bug(workspace / "repo")
    service, store, _ = build(workspace)
    monkeypatch.setattr(
        "synapse.api.routes.tools_platform.get_invocation_service",
        lambda *a, **k: service,
    )
    app.state.rate_limiter.reset()
    client = TestClient(app)
    analysis = client.post(
        "/api/v1/platform/project/analyze", json={"target_dir": str(repo)},
        headers={"Idempotency-Key": "resume-analysis"},
    ).json()["analysis_id"]
    task = client.post(
        "/api/v1/platform/coding/plan-fix", json={"analysis_id": analysis}
    ).json()["task_id"]
    pending = client.post(
        "/api/v1/platform/coding/run-tests",
        json={"task_id": task, "mode": "trusted_local", "trusted_local": True},
    )
    assert pending.status_code == 403
    approval_id = pending.json()["detail"]["approval_id"]
    assert service.approvals.approve(approval_id) is not None

    resumed = client.post(
        "/api/v1/platform/coding/resume",
        json={"task_id": task, "approval_id": approval_id},
    )
    assert resumed.status_code == 200, resumed.text
    # The resume succeeded; the continued test run honestly failed because the
    # bug was not patched in this scenario.
    assert resumed.json()["status"] == "resumed"
    assert resumed.json()["continued_status"] == "failed"
    assert resumed.json()["result"]["test_evidence"]["status"] == "failed"

    replay = client.post(
        "/api/v1/platform/coding/resume",
        json={"task_id": task, "approval_id": approval_id},
    )
    assert replay.status_code == 200
    # idempotent replay does not re-execute the provider tests
    assert replay.json()["continued_receipt"]["duplicate"] is True
