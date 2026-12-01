"""P1.4: git safety, isolated runner status, model patches, asset audit."""
from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from synapse.api.app import app
from synapse.api.coding_sandbox import (
    CodingSandboxContract,
    CodingSandboxUnavailable,
    DockerCodingSandbox,
)
from synapse.api.git_safety import assess_patch_targets, inspect_workspace
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import (
    InvocationRequest, InvocationStatus, Principal, action_fingerprint,
)
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

pytestmark = pytest.mark.integration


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
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "keep.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    return repo


def test_clean_git_workspace_allows_patch(git_repo):
    state = inspect_workspace(git_repo)
    assert state.is_repository and state.head
    assert not state.dirty
    assert assess_patch_targets(state, ["keep.py"])["status"] == "allowed"


def test_dirty_and_untracked_files_block_or_conflict(git_repo):
    (git_repo / "keep.py").write_text("x = 2\n", encoding="utf-8")
    (git_repo / "new.txt").write_text("user work", encoding="utf-8")
    state = inspect_workspace(git_repo)
    assert state.dirty and "keep.py" in state.modified and "new.txt" in state.untracked
    assert assess_patch_targets(state, ["keep.py"])["status"] == "conflict"
    assert assess_patch_targets(state, ["other.py"])["status"] == "conflict"
    assert assess_patch_targets(state, ["other.py"], allow_dirty=True)["status"] == "allowed"


def test_staged_changes_are_detected(git_repo):
    (git_repo / "keep.py").write_text("x = 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "keep.py"], cwd=git_repo, check=True)
    state = inspect_workspace(git_repo)
    assert "keep.py" in state.staged
    assert assess_patch_targets(state, ["keep.py"])["status"] == "conflict"


def test_docker_coding_backend_is_honest_when_unavailable(tmp_path):
    sandbox = DockerCodingSandbox(image="python@sha256:" + "a" * 64)
    if sandbox.available():
        pytest.skip("docker backend is available here; contract tests belong to Linux CI")
    with pytest.raises(CodingSandboxUnavailable):
        sandbox.build_command(CodingSandboxContract(
            execution_id="e", workspace_id=str(tmp_path), image=sandbox.image,
            command=("python", "-m", "pytest"), input_dir=str(tmp_path),
            output_dir=str(tmp_path / "out"),
        ))


def test_invalid_sandbox_contract_is_refused(tmp_path):
    sandbox = DockerCodingSandbox(image="python:latest")
    with pytest.raises(CodingSandboxUnavailable):
        sandbox.build_command(CodingSandboxContract(
            execution_id="e", workspace_id=str(tmp_path), image="python:latest",
            command=("python",), input_dir=str(tmp_path), output_dir=str(tmp_path),
        ))


def test_isolated_mode_is_blocked_without_backend(tmp_path):
    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "x.py").write_text("def add(a,b):\n    return a-b\n", encoding="utf-8")
    (project / "README.md").write_text("# Fixture\n", encoding="utf-8")
    service, store, _ = build(workspace)
    app.state.rate_limiter.reset()
    client_principal = Principal(
        principal_id="api-operator", tenant_id="local",
        capabilities=DEFAULT_OPERATOR_CAPABILITIES, workspace_root=workspace,
    )
    import asyncio

    analysis = asyncio.run(service.invoke(InvocationRequest(
        principal=client_principal, action_type="project", action_name="analyze",
        params={"target_dir": str(project)}, idempotency_key="iso-analysis",
        resource_scope=(str(workspace),), workspace_id=str(workspace),
    ))).result["analysis_id"]
    plan = asyncio.run(service.invoke(InvocationRequest(
        principal=client_principal, action_type="code", action_name="plan_fix",
        params={"analysis_id": analysis}, workspace_id=str(workspace),
    ))).result["task_id"]
    request = InvocationRequest(
        principal=client_principal, action_type="code", action_name="run_tests",
        params={"task_id": plan, "mode": "isolated"}, workspace_id=str(workspace),
    )
    pending = asyncio.run(service.invoke(request))
    approval_id = pending.result["approval_id"]
    service.approvals.approve(approval_id)
    from synapse.core.invocation import ApprovalReference
    import uuid

    result = asyncio.run(service.invoke(replace(
        request,
        approval=ApprovalReference(approval_id=approval_id, fingerprint=action_fingerprint(
            "code", "run_tests", request.params
        )),
        idempotency_key="iso-run-1",
    )))
    assert not result.success
    assert result.result["reason"] == "isolated_backend_unavailable"
    assert "trusted_local" in result.result["note"]


class FakeRouter:
    def __init__(self, payload):
        self.payload = payload

    async def execute(self, **kwargs):
        return {
            "success": True,
            "content": json.dumps(self.payload),
            "model_used": "controlled-local-adapter",
            "provider_used": "local_transformers",
        }


def _plan_task(workspace, service, principal_, target):
    import asyncio

    analysis = asyncio.run(service.invoke(InvocationRequest(
        principal=principal_, action_type="project", action_name="analyze",
        params={"target_dir": str(target)}, idempotency_key="model-analysis",
        resource_scope=(str(target),), workspace_id=str(workspace),
    ))).result["analysis_id"]
    return asyncio.run(service.invoke(InvocationRequest(
        principal=principal_, action_type="code", action_name="plan_fix",
        params={"analysis_id": analysis}, workspace_id=str(workspace),
    ))).result["task_id"]


def test_model_generated_patch_is_validated_and_not_auto_applied(tmp_path):
    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (project / "README.md").write_text("# Fixture\n", encoding="utf-8")
    service, store, _ = build(workspace)
    principal_ = Principal(
        principal_id="api-operator", tenant_id="local",
        capabilities=DEFAULT_OPERATOR_CAPABILITIES, workspace_root=workspace,
    )
    task_id = _plan_task(workspace, service, principal_, project)
    source = (project / "calc.py").read_text(encoding="utf-8").replace("a - b", "a + b")
    service.omnirouter = FakeRouter({
        "changes": [{"path": "calc.py", "updated_content": source}],
        "expected_effects": ["add returns the sum"],
        "justification": ["source-grounded fix"],
        "acceptance_criteria": ["tests pass"],
    })

    import asyncio

    result = asyncio.run(service.invoke(InvocationRequest(
        principal=principal_, action_type="code", action_name="propose_model_patch",
        params={"task_id": task_id}, workspace_id=str(workspace),
    )))
    assert result.success, result.error
    assert result.result["proposal"]["source"].startswith("model_generated:")
    assert "return a + b" in result.result["proposal"]["changes"][0]["unified_diff"]
    # The model did not apply anything: the working file is unchanged.
    assert "return a - b" in (project / "calc.py").read_text(encoding="utf-8")


def test_invalid_model_output_is_rejected(tmp_path):
    workspace = tmp_path / "workspace"
    project = workspace / "project"
    project.mkdir(parents=True)
    (project / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (project / "README.md").write_text("# Fixture\n", encoding="utf-8")
    service, store, _ = build(workspace)
    principal_ = Principal(
        principal_id="api-operator", tenant_id="local",
        capabilities=DEFAULT_OPERATOR_CAPABILITIES, workspace_root=workspace,
    )
    task_id = _plan_task(workspace, service, principal_, project)
    service.omnirouter = FakeRouter({"changes": [{"path": "../evil.py", "updated_content": "x"}]})

    import asyncio

    result = asyncio.run(service.invoke(InvocationRequest(
        principal=principal_, action_type="code", action_name="propose_model_patch",
        params={"task_id": task_id}, workspace_id=str(workspace),
    )))
    assert not result.success
    assert result.result["status"] == "invalid_proposal"
    assert not (workspace.parent / "evil.py").exists()


def test_model_assets_audit_is_honest(tmp_path):
    import json
    from synapse.models.assets_audit import audit_model_assets

    state = tmp_path / ".synapse"
    models = state / "models"
    model = models / "checkpoint"
    model.mkdir(parents=True)
    (model / "model.safetensors").write_bytes(b"checkpoint")
    (models / "registry.json").write_text(json.dumps({"models": [{
        "source": "Qwen/Qwen2.5-0.5B-Instruct",
        "local_path": str(model.relative_to(tmp_path)),
    }]}))
    adapter = state / "adapters" / "candidate"
    adapter.mkdir(parents=True)
    (adapter / "adapter_model.safetensors").write_bytes(b"adapter")
    (adapter / "training_manifest.json").write_text('{"run_id": "fixture"}')

    report = audit_model_assets(tmp_path)
    assert report["has_own_stable_synapse_base"] is False
    assert report["checkpoints"][0]["source"] == "Qwen/Qwen2.5-0.5B-Instruct"
    assert report["checkpoints"][0]["weight_bytes"] == len(b"checkpoint")
    assert report["adapter_count"] == 1


def test_model_assets_audit_lists_all_available_checkpoint_shards(tmp_path):
    import json
    from synapse.models.assets_audit import audit_model_assets

    registry = tmp_path / ".synapse" / "models" / "registry.json"
    registry.parent.mkdir(parents=True)
    model = registry.parent / "test-checkpoint"
    model.mkdir()
    registry.write_text(json.dumps({"models": [{"local_path": str(model)}]}))
    (model / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {
        "a": "model-00001-of-00002.safetensors",
        "b": "model-00002-of-00002.safetensors",
        "c": "model-00002-of-00002.safetensors",
    }}))
    (model / "model-00001-of-00002.safetensors").write_bytes(b"123")
    check = audit_model_assets(tmp_path)["checkpoints"][0]
    assert check["weight_bytes"] == 0
    (model / "model-00002-of-00002.safetensors").write_bytes(b"4567")
    check = audit_model_assets(tmp_path)["checkpoints"][0]
    assert check["weight_bytes"] == 7
