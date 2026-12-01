"""Offline restore helper for Synapse SQLite backups.

This module is intentionally a CLI-only tool: it never runs while the API
service is online, because replacing a live database file would corrupt
in-flight transactions. The HTTP endpoint ``POST /settings/restore/{backup_id}``
only writes a pending marker; this module performs the actual file swap when
the service is stopped.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

PROTOCOL_VERSION = "1.0"


def _target_db() -> Path:
    configured = os.getenv("SYNAPSE_DB_PATH")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(os.getenv("SYNAPSE_WORKSPACE_ROOT", os.getcwd())).resolve() / ".synapse" / "synapse.sqlite3"


def apply(backup: str | Path, *, force: bool = False) -> int:
    backup_path = Path(backup).expanduser().resolve()
    if not backup_path.is_file():
        print(f"backup not found: {backup_path}", file=sys.stderr)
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


import json as _json
import time as _time


def _lock_path(target: Path) -> Path:
    return target.parent / ".restore.lock"


def _acquire_lock(target: Path, timeout: float = 30.0) -> Path:
    lock = _lock_path(target)
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = _time.time() + timeout
    while _time.time() < deadline:
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return lock
        except FileExistsError:
            _time.sleep(0.2)
    raise RuntimeError("could not acquire restore lock")


def _release_lock(lock: Path) -> None:
    try:
        lock.unlink(missing_ok=True)
    except OSError:
        pass


def apply_pending(workspace_root: str | Path | None = None) -> list[str]:
    """Apply any pending offline restore markers found for *workspace_root*.

    Returns the list of backup ids that were applied. Safe to call at process
    start; uses a file lock so two instances cannot restore concurrently.
    """
    root = Path(workspace_root or os.getenv("SYNAPSE_WORKSPACE_ROOT", os.getcwd())).expanduser().resolve()
    pending_dir = root / ".synapse" / "restore_pending"
    if not pending_dir.is_dir():
        return []
    applied: list[str] = []
    target = _target_db() if False else None
    for marker in sorted(pending_dir.glob("*.json")):
        try:
            payload = _json.loads(marker.read_text(encoding="utf-8"))
        except Exception:
            continue
        backup = payload.get("backup_path")
        if not backup:
            continue
        backup_path = Path(backup)
        if not backup_path.is_file():
            continue
        try:
            lock = _acquire_lock(Path(os.getenv("SYNAPSE_DB_PATH") or (root / ".synapse" / "synapse.sqlite3")))
        except RuntimeError:
            continue
        try:
            apply(backup_path, force=True)
            marker.unlink(missing_ok=True)
            applied.append(str(payload.get("backup_id") or marker.stem))
        finally:
            _release_lock(lock)
    return applied
    parser = argparse.ArgumentParser(description="Offline restore of a Synapse backup")
    parser.add_argument("--backup", required=True, help="Path to a backup_*.sqlite3 file")
    parser.add_argument("--force", action="store_true", help="Overwrite without archiving")
    args = parser.parse_args(argv)
    return apply(args.backup, force=args.force)


if __name__ == "__main__":
    raise SystemExit(main())
