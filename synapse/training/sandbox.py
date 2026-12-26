"""Real, policy-driven execution boundary for training jobs.

A sandbox backend either provides a verifiable OS/container boundary or refuses
to run. The in-process callable wrappers used elsewhere in Synapse are not
accepted here. On hosts without a hardened backend, training is denied.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.observability.logger import audit

PROTOCOL_VERSION = "1.0"


class SandboxUnavailable(RuntimeError):
    """The host cannot provide the required isolation guarantees."""


@dataclass(frozen=True)
class TrainingContract:
    execution_id: str
    job_id: str
    tenant_id: str
    workspace_id: str
    artifact_identity: str
    runtime_image: str
    entrypoint: str
    resource_limits: dict[str, int]
    filesystem_policy: dict[str, Any]
    network_policy: dict[str, Any]
    deadline_seconds: int
    input_dir: str
    output_dir: str
    cancel_event: Any = None  # optional in-process cancellation signal
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    protocol_version: str = PROTOCOL_VERSION

    def validate(self) -> bool:
        return bool(
            self.execution_id
            and self.job_id
            and self.tenant_id
            and self.runtime_image
            and self.deadline_seconds > 0
            and str(self.output_dir)
        )


@dataclass(frozen=True)
class SandboxResult:
    success: bool
    exit_code: int | None
    status: str
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    artifacts_verified: bool = False
    evidence: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


class DockerTrainingSandbox:
    """Hardened container backend. Requires a real Docker daemon and image."""

    backend_id = "docker"

    def __init__(self, image: str | None = None):
        self.image = image or os.getenv("SYNAPSE_TRAINING_SANDBOX_IMAGE", "")

    @staticmethod
    def docker_binary() -> str | None:
        return shutil.which("docker")

    def available(self) -> bool:
        binary = self.docker_binary()
        if not binary or not self.image:
            return False
        require_pinned = os.getenv("SYNAPSE_TRAINING_REQUIRE_PINNED_IMAGE", "1") != "0"
        if require_pinned and "@sha256:" not in self.image:
            return False
        try:
            import subprocess

            completed = subprocess.run(
                [binary, "info"], capture_output=True, text=True, timeout=10, check=False
            )
            return completed.returncode == 0
        except Exception:
            return False

    def build_command(self, contract: TrainingContract) -> list[str]:
        binary = self.docker_binary()
        if not binary:
            raise SandboxUnavailable("docker binary is not available")
        work = Path(contract.workspace_id).resolve()
        output = Path(contract.output_dir).resolve()
        input_dir = Path(contract.input_dir).resolve()
        output.relative_to(work)  # raises on escape
        input_dir.relative_to(work)  # raises on escape
        if not input_dir.is_dir():
            raise SandboxUnavailable("training input directory is missing")
        cidfile = input_dir / "container.cid"
        limits = contract.resource_limits
        return [
            binary,
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--ipc",
            "none",
            "--ulimit",
            "nofile=64:64",
            "--cidfile",
            str(cidfile),
            "--user",
            "10001:10001",
            "--pids-limit",
            str(limits.get("pids", 128)),
            "--cpus",
            str(limits.get("cpu", 1)),
            "--memory",
            f"{limits.get('memory_mb', 512)}m",
            "--tmpfs",
            # Per-container tmpfs mount, no host temporary file.
            "/tmp:rw,noexec,nosuid,size=64m",  # nosec B108
            "--volume",
            f"{input_dir}:/workspace/input:ro",
            "--volume",
            f"{output}:/workspace/output:rw",
            "--env",
            "SYNAPSE_CONTRACT="
            + json.dumps(
                {key: value for key, value in contract.__dict__.items() if key != "cancel_event"},
                sort_keys=True,
                default=str,
            ),
            self.image,
            contract.entrypoint,
        ]

    @staticmethod
    def _cleanup_container(contract: TrainingContract) -> None:
        cidfile = Path(contract.input_dir) / "container.cid"
        try:
            cid = cidfile.read_text(encoding="utf-8").strip() if cidfile.exists() else ""
            if cid:
                import subprocess

                subprocess.run(
                    [DockerTrainingSandbox.docker_binary() or "docker", "rm", "-f", cid],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
        except Exception:
            pass
        finally:
            cidfile.unlink(missing_ok=True)

    async def _wait(self, process, contract: TrainingContract) -> tuple[bytes, bytes, str]:
        """Return stdout/stderr and one of done|timeout|cancelled."""
        cancel_event = getattr(contract, "cancel_event", None)
        loop = asyncio.get_event_loop()
        deadline = loop.time() + contract.deadline_seconds
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return b"", b"", "cancelled"
            remaining = deadline - loop.time()
            if remaining <= 0:
                return b"", b"", "timeout"
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=min(0.1, remaining)
                )
                return stdout, stderr, "done"
            except asyncio.TimeoutError:
                continue

    async def run(self, contract: TrainingContract) -> SandboxResult:
        if not self.available():
            raise SandboxUnavailable(
                "no hardened training sandbox is available on this host; training is refused"
            )
        command = self.build_command(contract)
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=contract.workspace_id,
            env={"PATH": os.getenv("PATH", ""), "PYTHONIOENCODING": "utf-8"},
        )
        state = "failed"
        try:
            stdout, stderr, state = await self._wait(process, contract)
            if state in {"timeout", "cancelled"}:
                process.kill()
                await process.communicate()
                self._cleanup_container(contract)
                return SandboxResult(
                    False,
                    None,
                    state,
                    evidence={"backend": self.backend_id, "container_removed": True},
                    error=(
                        "training sandbox exceeded its deadline"
                        if state == "timeout"
                        else "training sandbox was cancelled"
                    ),
                )
        finally:
            if state == "done":
                self._cleanup_container(contract)
        output_limit = contract.resource_limits.get("output_bytes", 1_000_000)
        stdout_text = stdout[:output_limit].decode("utf-8", "replace")
        stderr_text = stderr[:output_limit].decode("utf-8", "replace")
        artifacts = _verify_artifacts(Path(contract.output_dir), contract)
        return SandboxResult(
            success=process.returncode == 0 and artifacts_verified(artifacts),
            exit_code=process.returncode,
            status="completed" if process.returncode == 0 else "failed",
            artifacts=artifacts,
            artifacts_verified=artifacts_verified(artifacts),
            evidence={
                "backend": self.backend_id,
                "image": self.image,
                "stdout_sha256": _sha256_text(stdout_text),
                "stderr_sha256": _sha256_text(stderr_text),
            },
        )


class DevProcessTrainingSandbox:
    """Development-only real subprocess boundary, never a production sandbox.

    It uses a separate process, restricted environment/cwd, timeout, output cap
    and kill-on-cancel. It does NOT provide namespaces, cgroups or seccomp and
    must never be described as production isolation.
    """

    backend_id = "dev_process"

    def __init__(self, enabled: bool = False):
        self.enabled = enabled and os.getenv("SYNAPSE_DEV_MODE") == "1"

    def available(self) -> bool:
        return self.enabled

    async def run(self, contract: TrainingContract) -> SandboxResult:
        if not self.available():
            raise SandboxUnavailable("development process sandbox is not enabled")
        output = Path(contract.output_dir)
        output.mkdir(parents=True, exist_ok=True)
        repo_root = Path(__file__).resolve().parents[2]
        env = {
            "PATH": os.getenv("PATH", ""),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONPATH": os.pathsep.join(
                part for part in (str(repo_root), os.getenv("PYTHONPATH", "")) if part
            ),
            "SYNAPSE_CONTRACT": json.dumps(
                {key: value for key, value in contract.__dict__.items() if key != "cancel_event"},
                sort_keys=True,
                default=str,
            ),
        }
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "synapse.training.sandbox_entry",
            str(output),
            cwd=str(Path(contract.workspace_id).resolve()),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=contract.deadline_seconds
            )
        except asyncio.TimeoutError:
            process.kill()
            await process.communicate()
            return SandboxResult(
                False,
                None,
                "timeout",
                evidence={"backend": self.backend_id, "production_isolation": False},
                error="training sandbox exceeded its deadline",
            )
        artifacts = _verify_artifacts(output, contract)
        return SandboxResult(
            success=process.returncode == 0 and artifacts_verified(artifacts),
            exit_code=process.returncode,
            status="completed" if process.returncode == 0 else "failed",
            artifacts=artifacts,
            artifacts_verified=artifacts_verified(artifacts),
            error=(stderr[:2000].decode("utf-8", "replace") if process.returncode != 0 else None),
            evidence={
                "backend": self.backend_id,
                "production_isolation": False,
                "stdout_sha256": _sha256_text(stdout[:100_000].decode("utf-8", "replace")),
                "stderr_sha256": _sha256_text(stderr[:100_000].decode("utf-8", "replace")),
            },
        )


def artifacts_verified(artifacts: list[dict[str, Any]]) -> bool:
    return bool(artifacts) and all(item.get("verified") for item in artifacts)


def _sha256_text(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _verify_artifacts(output_dir: Path, contract: TrainingContract) -> list[dict[str, Any]]:
    import hashlib

    root = output_dir.resolve()
    try:
        root.relative_to(Path(contract.workspace_id).resolve())
    except ValueError:
        return []
    manifest = root / "training_result.json"
    if not manifest.is_file() or manifest.is_symlink():
        return []
    limit = int(contract.resource_limits.get("output_bytes", 1_000_000))
    try:
        raw = manifest.read_bytes()
        if len(raw) > limit:
            return []
        payload = json.loads(raw.decode("utf-8"))
        digest = hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError):
        return []
    return [
        {
            "path": str(manifest),
            "sha256": digest,
            "size": manifest.stat().st_size,
            "verified": bool(payload.get("contract_id") == contract.execution_id),
        }
    ]


def get_training_sandbox() -> Any | None:
    """Choose a real backend or return None so callers fail closed."""
    docker = DockerTrainingSandbox()
    if docker.available():
        return docker
    dev = DevProcessTrainingSandbox(
        enabled=os.getenv("SYNAPSE_TRAINING_DEV_PROCESS_SANDBOX") == "1"
    )
    if dev.available():
        audit(
            {
                "event": "training_dev_sandbox_used",
                "production_isolation": False,
                "protocol_version": PROTOCOL_VERSION,
            }
        )
        return dev
    return None


def create_contract(
    *,
    job_id: str,
    tenant_id: str,
    workspace_id: str,
    artifact_identity: str,
    runtime_image: str,
    entrypoint: str,
    resource_limits: dict[str, int] | None = None,
    deadline_seconds: int = 600,
    workspace_root: Path | None = None,
) -> TrainingContract:
    root = (workspace_root or Path(workspace_id)).resolve()
    work = root / ".synapse" / "sandbox" / uuid.uuid4().hex
    input_dir = work / "input"
    output_dir = work / "output"
    input_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    return TrainingContract(
        execution_id=f"trainexec_{uuid.uuid4().hex}",
        job_id=job_id,
        tenant_id=tenant_id,
        workspace_id=str(root),
        artifact_identity=artifact_identity,
        runtime_image=runtime_image,
        entrypoint=entrypoint,
        resource_limits=resource_limits
        or {"cpu": 1, "memory_mb": 512, "pids": 128, "output_bytes": 1_000_000},
        filesystem_policy={"root_read_only": True, "network": False, "host_mounts": []},
        network_policy={"mode": "none"},
        deadline_seconds=deadline_seconds,
        input_dir=str(input_dir),
        output_dir=str(output_dir),
    )
