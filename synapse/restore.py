"""Offline restore helper for Synapse SQLite backups.

The HTTP endpoint ``POST /settings/restore/{backup_id}`` only writes a pending
marker. The marker is applied by ``apply_pending`` during the next process
startup (before the database is opened) or manually by the CLI while the
service is stopped. Replacing a live database file while the service is running
would corrupt in-flight transactions.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "1.0"


def _target_db() -> Path:
    configured = os.getenv("SYNAPSE_DB_PATH")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home() / ".synapse" / "memory.db"


def backup_directory() -> Path:
    configured = os.getenv("SYNAPSE_BACKUP_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path.home() / ".synapse" / "backups"


def backup_file(backup_id: str) -> Path | None:
    """Return the validated backup path for *backup_id*, or ``None``."""
    if not backup_id.startswith("backup_") or any(
        character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
        for character in backup_id
    ):
        return None
    return backup_directory() / f"{backup_id}.sqlite3"


def verify_sqlite_backup(path: str | Path) -> bool:
    """Read-only integrity check for a backup before it can replace a DB."""
    candidate = Path(path).expanduser().resolve()
    if not candidate.is_file():
        return False
    try:
        connection = sqlite3.connect(f"file:{candidate.as_posix()}?mode=ro", uri=True)
        try:
            rows = connection.execute("PRAGMA integrity_check").fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    return bool(rows) and all(str(row[0]).lower() == "ok" for row in rows)


def apply(backup: str | Path, *, force: bool = False) -> int:
    backup_path = Path(backup).expanduser().resolve()
    if not backup_path.is_file():
        print(f"backup not found: {backup_path}", file=sys.stderr)
        return 2
    if not verify_sqlite_backup(backup_path):
        print(f"invalid SQLite backup: {backup_path}", file=sys.stderr)
        return 2
    target = _target_db()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not force:
        archived = target.with_suffix(target.suffix + ".pre-restore")
        shutil.copy2(target, archived)
        print(f"archived current database to {archived}")
    shutil.copy2(backup_path, target)
    print(f"restored {backup_path} -> {target}")
    return 0


def pending_restore_dir(workspace_root: str | Path | None = None) -> Path:
    root = (
        Path(workspace_root or os.getenv("SYNAPSE_WORKSPACE_ROOT", os.getcwd()))
        .expanduser()
        .resolve()
    )
    return root / ".synapse" / "restore_pending"


def write_pending_restore(
    backup_id: str,
    workspace_root: str | Path | None = None,
    *,
    backup_path: str | Path | None = None,
) -> Path | None:
    """Persist a restore request marker; return its path or ``None`` if invalid."""
    if backup_file(backup_id) is None:
        return None
    resolved_backup = backup_file(backup_id)
    if backup_path is not None:
        candidate = Path(backup_path).expanduser().resolve()
        if candidate != resolved_backup.resolve():
            return None
    if resolved_backup is None or not resolved_backup.is_file():
        return None
    directory = pending_restore_dir(workspace_root)
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / f"{backup_id}.json"
    payload = {
        "backup_id": backup_id,
        "backup_path": str(resolved_backup),
        "requested_at": datetime.now(UTC).isoformat(),
        "status": "pending_offline",
        "protocol_version": PROTOCOL_VERSION,
    }
    temporary = marker.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(marker)
    return marker


def _lock_path(target: Path) -> Path:
    return target.parent / ".restore.lock"


def _acquire_lock(target: Path, timeout: float = 30.0) -> Path:
    lock = _lock_path(target)
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return lock
        except FileExistsError:
            time.sleep(0.2)
    raise RuntimeError("could not acquire restore lock")


def _release_lock(lock: Path) -> None:
    try:
        lock.unlink(missing_ok=True)
    except OSError:
        pass


def _allowed_backup_path(raw: Any) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = Path(raw).expanduser().resolve()
    if candidate.parent != backup_directory().resolve():
        return None
    if not candidate.name.startswith("backup_") or candidate.suffix != ".sqlite3":
        return None
    return candidate


def apply_pending(workspace_root: str | Path | None = None) -> list[str]:
    """Apply pending restore markers found for *workspace_root*.

    Returns the list of backup ids that were applied. Safe to call at process
    start; uses a file lock and verifies the backup before replacing the DB.
    Invalid or out-of-directory markers are left untouched for manual review.
    """
    pending_dir = pending_restore_dir(workspace_root)
    if not pending_dir.is_dir():
        return []
    target = _target_db()
    applied: list[str] = []
    for marker in sorted(pending_dir.glob("*.json")):
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        backup_id = str(payload.get("backup_id") or "")
        backup_path = _allowed_backup_path(payload.get("backup_path"))
        if backup_path is None or backup_path != backup_file(backup_id):
            continue
        if not backup_path.is_file() or not verify_sqlite_backup(backup_path):
            continue
        try:
            lock = _acquire_lock(target)
        except RuntimeError:
            continue
        try:
            if apply(backup_path, force=False) == 0:
                marker.unlink(missing_ok=True)
                applied.append(str(payload.get("backup_id") or marker.stem))
        finally:
            _release_lock(lock)
    return applied


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline restore of a Synapse backup")
    parser.add_argument("--backup", required=True, help="Path to a backup_*.sqlite3 file")
    parser.add_argument("--force", action="store_true", help="Overwrite without archiving")
    args = parser.parse_args(argv)
    return apply(args.backup, force=args.force)


__all__ = [
    "PROTOCOL_VERSION",
    "apply",
    "apply_pending",
    "backup_directory",
    "backup_file",
    "main",
    "pending_restore_dir",
    "verify_sqlite_backup",
    "write_pending_restore",
]


if __name__ == "__main__":
    raise SystemExit(main())
