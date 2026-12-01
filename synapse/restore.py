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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline restore of a Synapse backup")
    parser.add_argument("--backup", required=True, help="Path to a backup_*.sqlite3 file")
    parser.add_argument("--force", action="store_true", help="Overwrite without archiving")
    args = parser.parse_args(argv)
    return apply(args.backup, force=args.force)


if __name__ == "__main__":
    raise SystemExit(main())
