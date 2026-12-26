"""Disposable coding workspace and verified patch transfer.

A disposable copy never mutates the user's live project. User changes are
included only when explicitly named, and secrets/ignored state are excluded.
Transfer back to the live project requires fresh preimage verification.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.api.git_safety import GitWorkspaceState

PROTOCOL_VERSION: str = "1.0"
EXCLUDED_PARTS: frozenset[str] = frozenset({
    ".git", ".synapse", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", "dist", "build",
})
EXCLUDED_NAMES: frozenset[str] = frozenset({".env", ".env.local", ".env.production"})
EXCLUDED_SUFFIXES: frozenset[str] = frozenset({".pem", ".key", ".p12", ".pfx"})
MAX_FILE_BYTES: int = 512_000


class WorkspaceTransferError(ValueError):
    """Preconditions for transferring a patch are not satisfied."""


@dataclass(frozen=True)
class DisposableWorkspace:
    workspace_id: str
    source: str
    path: str
    snapshot_digest: str
    files: dict[str, str] = field(default_factory=dict)
    git_state: dict[str, Any] = field(default_factory=dict)
    included_user_paths: tuple[str, ...] = ()
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "workspace_id": self.workspace_id, "source": self.source,
            "path": self.path, "snapshot_digest": self.snapshot_digest,
            "files": self.files, "git_state": self.git_state,
            "included_user_paths": list(self.included_user_paths),
            "created_at": self.created_at,
            "protocol_version": PROTOCOL_VERSION,
        }
        return payload

    @staticmethod
    def from_dict(payload: dict[str, Any]) -> "DisposableWorkspace":
        return DisposableWorkspace(
            workspace_id=str(payload["workspace_id"]), source=str(payload["source"]),
            path=str(payload["path"]), snapshot_digest=str(payload["snapshot_digest"]),
            files=dict(payload.get("files") or {}),
            git_state=dict(payload.get("git_state") or {}),
            included_user_paths=tuple(payload.get("included_user_paths") or ()),
            created_at=str(payload.get("created_at") or datetime.now(UTC).isoformat()),
        )


def _ignored(relative: Path) -> bool:
    parts = relative.parts
    return (
        any(part in EXCLUDED_PARTS for part in parts)
        or Path(relative).name in EXCLUDED_NAMES
        or Path(relative).name.startswith(".env.")
        or Path(relative).suffix.lower() in EXCLUDED_SUFFIXES
    )


def create_disposable_workspace(
    *, source: str | Path, workspace_root: str | Path,
    git_state: GitWorkspaceState,
    include_paths: tuple[str, ...] = (),
) -> DisposableWorkspace:
    """Copy a project into a fresh directory without touching the source."""
    root = Path(workspace_root).expanduser().resolve()
    src = Path(source).expanduser().resolve()
    src.relative_to(root)
    if not src.is_dir():
        raise WorkspaceTransferError("source project is not a directory")
    workspace_id = f"ws_{uuid.uuid4().hex}"
    target = root / ".synapse" / "coding-workspaces" / workspace_id
    if target.exists():
        raise WorkspaceTransferError("disposable workspace id collision")
    target.mkdir(parents=True)
    user_paths = set(include_paths)
    allowed_dirty = set(git_state.modified) | set(git_state.staged) | set(git_state.untracked)
    unknown = user_paths - allowed_dirty
    if unknown:
        raise WorkspaceTransferError(f"unknown user paths: {sorted(unknown)}")
    files: dict[str, str] = {}
    try:
        for item in sorted(src.rglob("*")):
            relative = item.relative_to(src)
            if _ignored(relative):
                continue
            if item.is_dir() and not item.is_symlink():
                (target / relative).mkdir(parents=True, exist_ok=True)
                continue
            if item.is_symlink() or not item.is_file():
                continue
            if item.stat().st_size > MAX_FILE_BYTES:
                continue
            (target / relative).parent.mkdir(parents=True, exist_ok=True)
            data = item.read_bytes()
            shutil.copyfile(item, target / relative)
            files[relative.as_posix()] = hashlib.sha256(data).hexdigest()
        digest = hashlib.sha256(
            json.dumps(files, sort_keys=True).encode("utf-8")
        ).hexdigest()
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return DisposableWorkspace(
        workspace_id=workspace_id, source=str(src), path=str(target),
        snapshot_digest=digest, files=files,
        git_state=git_state.to_dict(), included_user_paths=tuple(sorted(user_paths)),
    )


def verify_transfer(
    *, disposable: DisposableWorkspace, live_source: str | Path,
    target_paths: list[str],
) -> dict[str, Any]:
    """Compare live preimages with the disposable snapshot before transfer."""
    live = Path(live_source).expanduser().resolve()
    conflicts: list[str] = []
    digests: dict[str, str] = {}
    source_prefix = Path(disposable.source).name
    for name in target_paths:
        relative = Path(name)
        if parts := relative.parts:
            if parts[0] == source_prefix and name not in disposable.files:
                relative = Path(*parts[1:])
        normalized = relative.as_posix()
        path = live / relative
        if not path.is_file() or path.is_symlink():
            conflicts.append(f"{normalized}: missing or symlink")
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        digests[normalized] = digest
        expected = disposable.files.get(normalized)
        if expected is None or expected != digest:
            conflicts.append(f"{normalized}: live file changed since snapshot")
    return {
        "status": "conflict" if conflicts else "allowed",
        "conflicts": conflicts,
        "live_digests": digests,
        "snapshot_digest": disposable.snapshot_digest,
        "protocol_version": PROTOCOL_VERSION,
    }


def cleanup_disposable(path: str | Path, *, workspace_root: str | Path) -> None:
    """Delete ONLY a disposable workspace under the designated root."""
    root = (Path(workspace_root).expanduser().resolve() / ".synapse" / "coding-workspaces").resolve()
    target = Path(path).expanduser().resolve()
    if target == root or root not in target.parents:
        raise WorkspaceTransferError("refusing to clean a path outside coding-workspaces")
    shutil.rmtree(target, ignore_errors=True)


__all__ = [
    "EXCLUDED_PARTS",
    "PROTOCOL_VERSION",
    "DisposableWorkspace",
    "WorkspaceTransferError",
    "cleanup_disposable",
    "create_disposable_workspace",
    "verify_transfer",
]
