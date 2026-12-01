"""Training sandbox boundary: real refusal and verified execution evidence."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.core.invocation import InvocationRequest, Principal
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.capability_manager import CapabilityManager
from synapse.training.sandbox import (
    DevProcessTrainingSandbox,
    DockerTrainingSandbox,
    TrainingContract,
    _verify_artifacts,
    artifacts_verified,
    create_contract,
    get_training_sandbox,
)


def _service(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "synapse.training.sandbox.get_training_sandbox", lambda: None
    )
    from synapse.api.workspace_store import WorkspaceStore
    from synapse.security.approval_authority import ApprovalAuthority

    manager = CapabilityManager()
    manager.grant("model:train")
    store = WorkspaceStore(tmp_path / "workspace.sqlite3")
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(store),
    )
    register_platform_actions(service)
    return service


def _train_request(principal, key):
    return InvocationRequest(
        principal=principal,
        action_type="model",
        action_name="train",
        params={
            "model_id": "demo",
            "snapshot_id": "snap-1",
            "mode": "lora",
            "require_gpu": False,
            "mode_job": False,
        },
        idempotency_key=key,
    )


@pytest.mark.asyncio
async def test_training_is_denied_without_a_real_sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_TRAINING_ALLOW_UNISOLATED", "1")
    service = _service(tmp_path, monkeypatch)
    principal = Principal(
        principal_id="operator", workspace_root=tmp_path, capabilities=("model:train",)
    )
    pending = await service.invoke(_train_request(principal, "no-sandbox"))
    assert pending.requires_approval is True
    service.approvals.approve(pending.result["approval_id"])
    from synapse.core.invocation import ApprovalReference, action_fingerprint

    params = dict(_train_request(principal, "no-sandbox").params)
    approved = await service.invoke(
        InvocationRequest(
            principal=principal,
            action_type="model",
            action_name="train",
            params=params,
            idempotency_key="no-sandbox-2",
            approval=ApprovalReference(
                pending.result["approval_id"],
                action_fingerprint("model", "train", params),
            ),
        )
    )
    assert approved.success is False
    assert approved.status.value == "denied"
    assert "no real training sandbox" in (approved.error or "")


@pytest.mark.asyncio
async def test_dev_process_sandbox_runs_a_real_subprocess(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_DEV_MODE", "1")
    monkeypatch.setenv("SYNAPSE_TRAINING_DEV_PROCESS_SANDBOX", "1")
    sandbox = DevProcessTrainingSandbox(enabled=True)
    assert sandbox.available() is True
    contract = create_contract(
        job_id="job-1",
        tenant_id="tenant-a",
        workspace_id=str(tmp_path),
        artifact_identity="snap-1",
        runtime_image="dev-process",
        entrypoint="synapse.training.sandbox_entry",
        deadline_seconds=30,
        workspace_root=tmp_path,
    )
    result = await sandbox.run(contract)
    assert result.success is True
    assert result.artifacts_verified is True
    assert result.evidence["production_isolation"] is False
    manifest = Path(contract.output_dir) / "training_result.json"
    assert json.loads(manifest.read_text(encoding="utf-8"))["contract_id"] == contract.execution_id


@pytest.mark.asyncio
async def test_sandbox_rejects_missing_artifact(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNAPSE_DEV_MODE", "1")
    sandbox = DevProcessTrainingSandbox(enabled=True)
    contract = create_contract(
        job_id="job-2",
        tenant_id="tenant-a",
        workspace_id=str(tmp_path),
        artifact_identity="snap-2",
        runtime_image="dev-process",
        entrypoint="synapse.training.sandbox_entry",
        deadline_seconds=30,
        workspace_root=tmp_path,
    )
    # Point the verifier at an empty directory: no result manifest.
    empty = tmp_path / "empty-output"
    empty.mkdir()
    bad = TrainingContract(
        **{**contract.__dict__, "output_dir": str(empty)}
    )
    artifacts = _verify_artifacts(empty, bad)
    assert artifacts == []
    assert artifacts_verified(artifacts) is False


def test_artifact_verification_rejects_paths_outside_workspace(tmp_path):
    outside = tmp_path.parent / "outside-output"
    outside.mkdir(exist_ok=True)
    contract = TrainingContract(
        execution_id="exec-1",
        job_id="job-3",
        tenant_id="tenant-a",
        workspace_id=str(tmp_path),
        artifact_identity="snap-3",
        runtime_image="img",
        entrypoint="entry",
        resource_limits={},
        filesystem_policy={},
        network_policy={},
        deadline_seconds=30,
        input_dir=str(tmp_path / "input"),
        output_dir=str(outside),
    )
    assert _verify_artifacts(outside, contract) == []


def test_docker_backend_never_claims_unverified_isolation(monkeypatch):
    monkeypatch.delenv("SYNAPSE_TRAINING_SANDBOX_IMAGE", raising=False)
    monkeypatch.delenv("SYNAPSE_TRAINING_DEV_PROCESS_SANDBOX", raising=False)
    monkeypatch.setattr("synapse.training.sandbox.shutil.which", lambda _name: None)
    sandbox = DockerTrainingSandbox()
    assert sandbox.available() is False
    assert get_training_sandbox() is None
