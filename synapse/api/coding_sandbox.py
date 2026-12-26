"""Hardened, disposable Docker runner for coding test execution.

This is a separate contract from the training sandbox: it runs a prepared
project snapshot with a fixed, version-pinned image, never the user's live
workspace. A backend either satisfies the contract or refuses to run. On this
Windows development host Docker is unavailable, so ``available()`` is False
and the coding workflow reports ``unavailable`` rather than falling back.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"


class CodingSandboxUnavailable(RuntimeError):
    """No verified isolation backend is available."""


@dataclass(frozen=True)
class CodingSandboxContract:
    execution_id: str
    workspace_id: str
    image: str
    command: tuple[str, ...]
    input_dir: str
    output_dir: str
    deadline_seconds: int = 120
    cpu_limit: float = 1.0
    memory_mb: int = 1024
    pids_limit: int = 64
    network: str = "none"
    read_only: bool = True
    cancel_event: Any = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    protocol_version: str = PROTOCOL_VERSION

    def validate(self) -> bool:
        return bool(
            self.execution_id
            and self.workspace_id
            and "@sha256:" in self.image
            and self.command
            and self.deadline_seconds > 0
            and self.input_dir
            and self.output_dir
        )


@dataclass(frozen=True)
class CodingSandboxResult:
    status: str  # passed | failed | timeout | cancelled | unavailable
    exit_code: int | None
    output: str
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    artifacts_verified: bool = False
    evidence: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


class DockerCodingSandbox:
    """Hardened container runner with a digest-pinned, allow-listed image."""

    backend_id = "docker_coding"

    def __init__(self, image: str | None = None):
        self.image = image or os.getenv("SYNAPSE_CODING_SANDBOX_IMAGE", "")

    @staticmethod
    def docker_binary() -> str | None:
        return shutil.which("docker")

    def available(self) -> bool:
        if not self.docker_binary() or not self.image or "@sha256:" not in self.image:
            return False
        allowed = {
            item.strip()
            for item in os.getenv("SYNAPSE_CODING_SANDBOX_ALLOWED_IMAGES", self.image).split(",")
            if item.strip()
        }
        if self.image not in allowed:
            return False
        try:
            completed = subprocess.run(
                [self.docker_binary(), "info", "--format", "{{json .SecurityOptions}}"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if completed.returncode != 0:
                return False
            # Docker loads its built-in filter by default. An explicit
            # seccomp=default would request a file named "default".
            options = json.loads(completed.stdout)
            return isinstance(options, list) and "name=seccomp,profile=builtin" in options
        except (OSError, subprocess.SubprocessError, ValueError):
            return False

    def build_command(self, contract: CodingSandboxContract) -> list[str]:
        if not self.available():
            raise CodingSandboxUnavailable("docker coding backend is unavailable")
        if not contract.validate():
            raise CodingSandboxUnavailable("coding sandbox contract is invalid")
        root = Path(contract.workspace_id).expanduser().resolve()
        inputs = Path(contract.input_dir).expanduser().resolve()
        output = Path(contract.output_dir).expanduser().resolve()
        inputs.relative_to(root)
        output.relative_to(root)
        if not inputs.is_dir():
            raise CodingSandboxUnavailable("prepared input snapshot is missing")
        output.mkdir(parents=True, exist_ok=True)
        cidfile = output / f".{contract.execution_id}.cid"
        return [
            self.docker_binary(),
            "run",
            "--cidfile",
            str(cidfile),
            "--rm",
            "--network",
            contract.network,
            "--read-only" if contract.read_only else "--read-write",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(contract.pids_limit),
            "--cpus",
            str(contract.cpu_limit),
            "--memory",
            f"{contract.memory_mb}m",
            "--user",
            "65534:65534",
            "-v",
            f"{inputs}:/workspace:ro",
            "-v",
            f"{output}:/output:rw",
            "--workdir",
            "/output",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "PYTHONIOENCODING=utf-8",
            self.image,
            *contract.command,
        ]

    def run(self, contract: CodingSandboxContract) -> CodingSandboxResult:
        command = self.build_command(contract)
        cancel_event = contract.cancel_event
        if cancel_event is not None and cancel_event.is_set():
            return CodingSandboxResult(
                "cancelled",
                None,
                "",
                evidence={
                    "backend": self.backend_id,
                    "production_isolation": True,
                },
            )
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=float(contract.deadline_seconds),
                check=False,
            )
            exit_code = completed.returncode
            output = (completed.stdout + "\n" + completed.stderr)[:12000]
            status = "passed" if exit_code == 0 else "failed"
        except subprocess.TimeoutExpired as exc:
            exit_code = None
            output = str(exc)[:12000]
            status = "timeout"
        finally:
            self._cleanup(contract)

        artifacts: list[dict[str, Any]] = []
        output_dir = Path(contract.output_dir).expanduser().resolve()
        for item in sorted(output_dir.glob("*.json")):
            if item.is_symlink():
                continue
            digest = hashlib.sha256(item.read_bytes()).hexdigest()
            artifacts.append({"path": item.name, "sha256": digest, "bytes": item.stat().st_size})
        return CodingSandboxResult(
            status=status,
            exit_code=exit_code,
            output=output,
            artifacts=artifacts,
            artifacts_verified=bool(artifacts),
            evidence={
                "backend": self.backend_id,
                "production_isolation": True,
                "image": contract.image,
                "network": contract.network,
                "read_only_root": contract.read_only,
                "non_root": True,
                "docker_socket": False,
                "no_new_privileges": True,
                "command": list(contract.command),
            },
        )

    @staticmethod
    def _cleanup(contract: CodingSandboxContract) -> None:
        output = Path(contract.output_dir).expanduser().resolve()
        cidfile = output / f".{contract.execution_id}.cid"
        if not cidfile.is_file():
            return
        cid = cidfile.read_text(encoding="utf-8", errors="replace").strip()
        cidfile.unlink(missing_ok=True)
        if not cid:
            return
        try:
            subprocess.run(
                ["docker", "rm", "-f", cid],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def prepare_snapshot(*, source: str | Path, workspace_root: str | Path, execution_id: str) -> Path:
    """Copy a project into a disposable directory, excluding user state."""
    root = Path(workspace_root).expanduser().resolve()
    src = Path(source).expanduser().resolve()
    src.relative_to(root)
    exclude = {".git", ".synapse", ".venv", "node_modules", "__pycache__"}
    target = root / ".synapse" / "coding-snapshots" / execution_id
    if target.exists():
        raise CodingSandboxUnavailable("snapshot directory already exists")
    target.mkdir(parents=True)
    for item in src.rglob("*"):
        if any(part in exclude for part in item.relative_to(src).parts):
            continue
        relative = item.relative_to(src)
        if item.is_dir() and not item.is_symlink():
            (target / relative).mkdir(parents=True, exist_ok=True)
        elif item.is_file() and not item.is_symlink():
            (target / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target / relative)
    return target


__all__ = [
    "PROTOCOL_VERSION",
    "CodingSandboxContract",
    "CodingSandboxResult",
    "CodingSandboxUnavailable",
    "DockerCodingSandbox",
    "prepare_snapshot",
]
