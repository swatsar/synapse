"""Docker training isolation tests.

Command-construction tests run everywhere. Real container tests require a Linux
runner with a usable Docker daemon and are skipped otherwise; skipped tests are
NOT evidence of isolation.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from synapse.training.sandbox import (
    DockerTrainingSandbox,
    create_contract,
)

LINUX_DOCKER = sys.platform.startswith("linux") and os.path.exists("/var/run/docker.sock")


@pytest.fixture
def contract(tmp_path):
    image = os.getenv("SYNAPSE_CI_PYTHON_IMAGE", "")
    if not image:
        image = (Path(__file__).parents[2] / "docker/ci-python-image.txt").read_text().strip()
    result = create_contract(
        job_id="linux-job",
        tenant_id="tenant-a",
        workspace_id=str(tmp_path),
        artifact_identity="snapshot-a",
        runtime_image=image,
        entrypoint="/workspace/input/check-training",
        deadline_seconds=30,
        workspace_root=tmp_path,
    )
    if LINUX_DOCKER:
        # Give container UID 10001 write access inside this private fixture only.
        tmp_path.chmod(0o700)
        Path(result.output_dir).chmod(0o733)
        entry = Path(__file__).parents[2] / "synapse/training/sandbox_entry.py"
        inputs = Path(result.input_dir)
        (inputs / "entry.py").write_bytes(entry.read_bytes())
        probe = inputs / "check-training"
        probe.write_text(
            """#!/usr/local/bin/python3
import os, runpy, sys, time
from pathlib import Path
assert os.getuid() == 10001
assert set(os.listdir("/sys/class/net")) == {"lo"}
assert "Seccomp:\\t2" in Path("/proc/self/status").read_text()
if Path("/workspace/input/wait").exists():
    time.sleep(30)
sys.argv = ["/workspace/input/entry.py", "/workspace/output"]
runpy.run_path(sys.argv[0], run_name="__main__")
""",
            encoding="utf-8",
            newline="\n",
        )
        probe.chmod(0o755)
    return result


def test_command_has_hardened_flags(monkeypatch, contract):
    monkeypatch.setenv("SYNAPSE_TRAINING_SANDBOX_IMAGE", contract.runtime_image)
    monkeypatch.setattr(
        DockerTrainingSandbox, "docker_binary", staticmethod(lambda: "/usr/bin/docker")
    )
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
    monkeypatch.setattr(
        DockerTrainingSandbox, "docker_binary", staticmethod(lambda: "/usr/bin/docker")
    )
    monkeypatch.setenv("SYNAPSE_TRAINING_REQUIRE_PINNED_IMAGE", "1")
    assert DockerTrainingSandbox().available() is False


@pytest.mark.skipif(not LINUX_DOCKER, reason="requires Linux with a Docker daemon")
@pytest.mark.asyncio
async def test_real_container_runs_as_non_root_with_no_network(contract, monkeypatch):
    """Real Linux verification. Not executed on Windows hosts."""
    monkeypatch.setenv("SYNAPSE_TRAINING_SANDBOX_IMAGE", contract.runtime_image)
    sandbox = DockerTrainingSandbox()
    assert sandbox.available(), "Docker daemon and pinned Python image required"
    result = await sandbox.run(contract)
    assert result.success is True
    assert result.evidence["backend"] == "docker"
    assert result.artifacts_verified


@pytest.mark.skipif(not LINUX_DOCKER, reason="requires Linux with a Docker daemon")
@pytest.mark.asyncio
async def test_real_container_timeout_removes_container(contract, monkeypatch):
    monkeypatch.setenv("SYNAPSE_TRAINING_SANDBOX_IMAGE", contract.runtime_image)
    sandbox = DockerTrainingSandbox()
    assert sandbox.available(), "Docker daemon and pinned Python image required"
    (Path(contract.input_dir) / "wait").touch()
    short = contract.__class__(**{**contract.__dict__, "deadline_seconds": 1})
    result = await sandbox.run(short)
    assert result.status == "timeout"
    assert result.evidence["container_removed"]
    assert not (Path(short.input_dir) / "container.cid").exists()
