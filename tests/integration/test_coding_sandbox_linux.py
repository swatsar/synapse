"""Canaries for the real Linux Docker coding runner.

These tests are meaningful only on a Linux host with a pinned, approved image.
They use synthetic canaries, never real secrets. On Windows they skip; that
skip is NOT evidence of isolation.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from synapse.api.coding_sandbox import (
    CodingSandboxContract,
    CodingSandboxUnavailable,
    DockerCodingSandbox,
    prepare_snapshot,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def sandbox(monkeypatch):
    pinned = os.getenv("SYNAPSE_CI_PYTHON_IMAGE")
    image = pinned or os.getenv("SYNAPSE_CODING_SANDBOX_IMAGE", "")
    if pinned:
        monkeypatch.setenv("SYNAPSE_CODING_SANDBOX_ALLOWED_IMAGES", pinned)
    backend = DockerCodingSandbox(image=image)
    if pinned:
        assert backend.available(), "CI requires a Docker daemon with built-in seccomp"
    elif not backend.available():
        pytest.skip("no verified Linux Docker coding backend on this host")
    return backend


def _contract(workspace: Path, sandbox: DockerCodingSandbox, snapshot: Path, output: Path):
    return CodingSandboxContract(
        execution_id="canary-1",
        workspace_id=str(workspace),
        image=sandbox.image,
        command=(
            "python",
            "-c",
            "import os; assert os.getuid() == 65534; "
            "assert set(os.listdir('/sys/class/net')) == {'lo'}; "
            "assert 'Seccomp:\\t2' in open('/proc/self/status').read()",
        ),
        input_dir=str(snapshot),
        output_dir=str(output),
        deadline_seconds=60,
    )


def test_container_runs_non_root_and_no_network(sandbox, tmp_path):
    workspace = tmp_path / "workspace"
    source = workspace / "project"
    source.mkdir(parents=True)
    (source / "canary.py").write_text("# synthetic\n", encoding="utf-8")
    snapshot = prepare_snapshot(source=source, workspace_root=workspace, execution_id="snap-1")
    output = workspace / ".synapse" / "coding-output" / "canary-1"
    result = sandbox.run(_contract(workspace, sandbox, snapshot, output))
    assert result.status == "passed"
    assert result.exit_code == 0
    assert result.evidence["non_root"] is True
    assert result.evidence["network"] == "none"
    assert result.evidence["docker_socket"] is False


def test_no_host_secret_and_no_snapshot_mutation(sandbox, tmp_path):
    workspace = tmp_path / "workspace"
    source = workspace / "project"
    source.mkdir(parents=True)
    (source / "canary.py").write_text("# synthetic\n", encoding="utf-8")
    secret = workspace / "secret-canary.txt"
    secret.write_text("SYNTHETIC_CANARY", encoding="utf-8")
    snapshot = prepare_snapshot(source=source, workspace_root=workspace, execution_id="snap-2")
    output = workspace / ".synapse" / "coding-output" / "canary-2"
    result = sandbox.run(_contract(workspace, sandbox, snapshot, output))
    assert result.status == "passed", result.output
    assert "SYNTHETIC_CANARY" not in result.output
    assert (source / "canary.py").read_text(encoding="utf-8") == "# synthetic\n"


def test_container_cleanup_and_artifact_integrity(sandbox, tmp_path):
    workspace = tmp_path / "workspace"
    source = workspace / "project"
    source.mkdir(parents=True)
    (source / "canary.py").write_text("# synthetic\n", encoding="utf-8")
    snapshot = prepare_snapshot(source=source, workspace_root=workspace, execution_id="snap-3")
    output = workspace / ".synapse" / "coding-output" / "canary-3"
    result = sandbox.run(_contract(workspace, sandbox, snapshot, output))
    assert result.status == "passed", result.output
    assert not list(output.glob(".*.cid"))
    assert all(item.get("sha256") for item in result.artifacts)


def test_unverified_backend_never_runs(sandbox, tmp_path):
    with pytest.raises(CodingSandboxUnavailable):
        sandbox.build_command(
            CodingSandboxContract(
                execution_id="bad",
                workspace_id=str(tmp_path),
                image="python:latest",
                command=("-c", "print(1)"),
                input_dir=str(tmp_path),
                output_dir=str(tmp_path / "out"),
            )
        )
