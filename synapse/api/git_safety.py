"""Read-only Git workspace inspection and patch-target safety policy.

No destructive Git command is ever issued here. The inspector reports state;
the policy decides whether a proposal or application may proceed. User changes
are never reset, cleaned, stashed or overwritten implicitly.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"

# Porcelain XY codes that mean the path has user-owned changes.
DIRTY_CODES: frozenset[str] = frozenset({"M", "A", "D", "R", "C", "U", "?", "!"})


class GitSafetyError(RuntimeError):
    """Inspection failed; a patch must not be applied on unknown state."""


@dataclass(frozen=True)
class GitWorkspaceState:
    is_repository: bool
    root: str | None
    branch: str | None
    head: str | None
    modified: tuple[str, ...] = ()
    staged: tuple[str, ...] = ()
    untracked: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    submodules: tuple[str, ...] = ()
    worktrees: tuple[str, ...] = ()
    command_error: str | None = None
    protocol_version: str = PROTOCOL_VERSION

    @property
    def dirty(self) -> bool:
        return bool(self.modified or self.staged or self.untracked or self.conflicts)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "is_repository": self.is_repository,
            "root": self.root,
            "branch": self.branch,
            "head": self.head,
            "modified": list(self.modified),
            "staged": list(self.staged),
            "untracked": list(self.untracked),
            "conflicts": list(self.conflicts),
            "submodules": list(self.submodules),
            "worktrees": list(self.worktrees),
            "dirty": self.dirty,
            "protocol_version": PROTOCOL_VERSION,
        }
        if self.command_error:
            payload["command_error"] = self.command_error
        return payload


def _git(path: Path, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "TEMP": os.environ.get("TEMP", ""),
        "TMP": os.environ.get("TMP", ""),
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_ALL": "C",
    }
    return subprocess.run(
        ["git", *args], cwd=str(path), env=env, capture_output=True,
        text=True, timeout=timeout, check=False, errors="replace",
    )


def inspect_workspace(path: str | Path) -> GitWorkspaceState:
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise GitSafetyError("workspace directory does not exist")
    try:
        check = _git(root, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.SubprocessError) as exc:
        return GitWorkspaceState(False, None, None, None, command_error=str(exc)[:300])
    if check.returncode != 0:
        return GitWorkspaceState(False, None, None, None)
    repo_root = check.stdout.strip().replace("\r", "")
    try:
        branch = _git(root, "branch", "--show-current").stdout.strip() or None
        head = _git(root, "rev-parse", "HEAD").stdout.strip() or None
        status = _git(root, "status", "--porcelain=v1", "-z")
        submodules = _git(root, "submodule", "status")
        worktrees = _git(root, "worktree", "list", "--porcelain")
    except (OSError, subprocess.SubprocessError) as exc:
        return GitWorkspaceState(True, repo_root, branch, head, command_error=str(exc)[:300])

    modified: list[str] = []
    staged: list[str] = []
    untracked: list[str] = []
    conflicts: list[str] = []
    for entry in status.stdout.split("\0"):
        if len(entry) < 4:
            continue
        xy, name = entry[:2], entry[3:].strip()
        if not name:
            continue
        if xy in {"UU", "AA", "DD", "AU", "UA", "DU", "UD"}:
            conflicts.append(name)
        elif "?" in xy:
            untracked.append(name)
        elif xy[0] in DIRTY_CODES and xy[0] != " ":
            staged.append(name)
        elif xy[1] in DIRTY_CODES and xy[1] != " ":
            modified.append(name)
    return GitWorkspaceState(
        is_repository=True, root=repo_root, branch=branch, head=head,
        modified=tuple(modified), staged=tuple(staged), untracked=tuple(untracked),
        conflicts=tuple(conflicts),
        submodules=tuple(line.strip() for line in submodules.stdout.splitlines() if line.strip()),
        worktrees=tuple(line.strip() for line in worktrees.stdout.splitlines() if line.strip()),
    )


def assess_patch_targets(
    state: GitWorkspaceState,
    targets: list[str],
    *,
    allow_dirty: bool = False,
) -> dict[str, Any]:
    """Return a decision for patch targets; conflict wins over any consent."""
    if not state.is_repository:
        return {
            "status": "allowed", "reason": "not_a_git_repository",
            "blocked_paths": [], "state": state.to_dict(),
        }
    if state.command_error:
        return {
            "status": "denied", "reason": "git_inspection_failed",
            "blocked_paths": [], "state": state.to_dict(),
        }
    if state.conflicts:
        return {
            "status": "conflict", "reason": "existing_merge_conflicts",
            "blocked_paths": list(state.conflicts), "state": state.to_dict(),
        }
    owned = set(state.modified) | set(state.staged) | set(state.untracked)
    blocked = sorted(name for name in targets if name in owned)
    if blocked:
        return {
            "status": "conflict", "reason": "patch_touches_user_changes",
            "blocked_paths": blocked, "state": state.to_dict(),
        }
    if state.dirty and not allow_dirty:
        return {
            "status": "conflict", "reason": "dirty_worktree_requires_explicit_mode",
            "blocked_paths": [], "state": state.to_dict(),
        }
    return {
        "status": "allowed",
        "reason": "clean" if not state.dirty else "explicit_dirty_mode",
        "blocked_paths": [], "state": state.to_dict(),
    }


__all__ = [
    "DIRTY_CODES",
    "GitSafetyError",
    "GitWorkspaceState",
    "assess_patch_targets",
    "inspect_workspace",
]
