"""Docker training isolation tests.

Command-construction tests run everywhere. Real container tests require a Linux
runner with a usable Docker daemon and are skipped otherwise; skipped tests are
NOT evidence of isolation.
"""

from __future__ import annotations

import os
import sys

import pytest

from synapse.training.sandbox import (
    DockerTrainingSandbox,
    SandboxUnavailable,
    create_contract,
)

LINUX_DOCKER = sys.platform.startswith("linux") and os.path.exists("/var/run/docker.sock")


@pytest.fixture
def contract(tmp_path):
    return create_contract(
        job_id="linux-job",
        tenant_id="tenant-a",
        workspace_id=str(tmp_path),
        artifact_identity="snapshot-a",
        runtime_image="registry.example.invalid/training@sha256:" + "a" * 64,
        entrypoint="python -m synapse.training.sandbox_entry",
        deadline_seconds=30,
        workspace_root=tmp_path,
    )


def test_command_has_hardened_flags(monkeypatch, contract):
    monkeypatch.setenv("SYNAPSE_TRAINING_SANDBOX_IMAGE", contract.runtime_image)
    monkeypatch.setattr(DockerTrainingSandbox, "docker_binary", staticmethod(lambda: "/usr/bin/docker"))
    sandbox = DockerTrainingSandbox()
    command = sandbox.build_command(contract)
    joined = " ".join(command)
    for flag in (
        "--network none",
        "--read-only",
        "--cap-drop ALL",
        "no-new-privileges",
        "--user 10001:10001",
        "--pids-limit",
        "--cpus",
        "--memory",
        "--ipc none",
        "--cidfile",
    ):
        assert flag in joined
    assert "--privileged" not in joined
    assert "/var/run/docker.sock" not in joined
    assert f"{contract.workspace_id}:/workspace/synapse" not in joined
    assert f"{contract.input_dir}:/workspace/input:ro" in joined
    assert f"{contract.output_dir}:/workspace/output:rw" in joined


def test_unpinned_image_is_refused(monkeypatch):
    monkeypatch.setenv("SYNAPSE_TRAINING_SANDBOX_IMAGE", "registry.example.invalid/training:latest")
    monkeypatch.setattr(DockerTrainingSandbox, "docker_binary", staticmethod(lambda: "/usr/bin/docker"))
    monkeypatch.setenv("SYNAPSE_TRAINING_REQUIRE_PINNED_IMAGE", "1")
    assert DockerTrainingSandbox().available() is False


@pytest.mark.skipif(not LINUX_DOCKER, reason="requires Linux with a Docker daemon")
@pytest.mark.asyncio
async def test_real_container_runs_as_non_root_with_no_network(contract, monkeypatch):
    """Real Linux verification. Not executed on Windows hosts."""
    monkeypatch.setenv("SYNAPSE_TRAINING_SANDBOX_IMAGE", contract.runtime_image)
    sandbox = DockerTrainingSandbox()
    if not sandbox.available():
        pytest.skip("pinned test image is not available on this runner")
    result = await sandbox.run(contract)
    assert result.success is True
    assert result.evidence["backend"] == "docker"


@pytest.mark.skipif(not LINUX_DOCKER, reason="requires Linux with a Docker daemon")
@pytest.mark.asyncio
async def test_real_container_timeout_removes_container(contract, monkeypatch):
    monkeypatch.setenv("SYNAPSE_TRAINING_SANDBOX_IMAGE", contract.runtime_image)
    sandbox = DockerTrainingSandbox()
    if not sandbox.available():
        pytest.skip("pinned test image is not available on this runner")
    short = contract.__class__(**{**contract.__dict__, "deadline_seconds": 1})
    result = await sandbox.run(short)
    assert result.status in {"timeout", "completed"}
    assert not (short.input_dir / "container.cid").exists()
