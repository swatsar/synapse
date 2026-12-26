"""Offline restore helpers: integrity, path confinement, pending-marker flow."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from synapse import restore

pytestmark = pytest.mark.unit


def _make_db(path: Path, table: str, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(f"CREATE TABLE {table}(value TEXT)")
        connection.execute(f"INSERT INTO {table}(value) VALUES (?)", (value,))
        connection.commit()


def _prepare(tmp_path: Path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    backups = tmp_path / "backups"
    backups.mkdir()
    target = tmp_path / "memory.sqlite3"
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("SYNAPSE_BACKUP_DIR", str(backups))
    monkeypatch.setenv("SYNAPSE_DB_PATH", str(target))
    backup_id = "backup_" + "a" * 32
    backup = backups / f"{backup_id}.sqlite3"
    return workspace, backups, target, backup_id, backup


def test_apply_pending_restores_verified_backup_and_archives_current_db(tmp_path, monkeypatch):
    workspace, _, target, backup_id, backup = _prepare(tmp_path, monkeypatch)
    _make_db(target, "current_state", "old")
    _make_db(backup, "restored_state", "new")
    marker = restore.write_pending_restore(backup_id, workspace)
    assert marker is not None and marker.is_file()

    applied = restore.apply_pending(workspace)

    assert applied == [backup_id]
    assert not marker.exists()
    with sqlite3.connect(target) as connection:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "restored_state" in tables
        assert "current_state" not in tables
        assert connection.execute("SELECT value FROM restored_state").fetchone() == ("new",)
    archived = target.with_suffix(target.suffix + ".pre-restore")
    assert archived.is_file()
    with sqlite3.connect(archived) as connection:
        assert connection.execute("SELECT value FROM current_state").fetchone() == ("old",)


def test_apply_pending_rejects_marker_outside_backup_directory(tmp_path, monkeypatch):
    workspace, _, target, backup_id, _ = _prepare(tmp_path, monkeypatch)
    _make_db(target, "current_state", "safe")
    outside = tmp_path / "outside.sqlite3"
    _make_db(outside, "evil_state", "bad")
    pending = restore.pending_restore_dir(workspace)
    pending.mkdir(parents=True)
    marker = pending / f"{backup_id}.json"
    marker.write_text(
        json.dumps(
            {
                "backup_id": backup_id,
                "backup_path": str(outside),
                "status": "pending_offline",
            }
        ),
        encoding="utf-8",
    )

    assert restore.apply_pending(workspace) == []
    assert marker.is_file()
    with sqlite3.connect(target) as connection:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "current_state" in tables
        assert "evil_state" not in tables


def test_apply_pending_rejects_invalid_sqlite_backup(tmp_path, monkeypatch):
    workspace, _, target, backup_id, backup = _prepare(tmp_path, monkeypatch)
    _make_db(target, "current_state", "safe")
    backup.write_text("not a sqlite database", encoding="utf-8")
    marker = restore.write_pending_restore(backup_id, workspace)
    assert marker is not None
    assert restore.verify_sqlite_backup(backup) is False

    assert restore.apply_pending(workspace) == []
    assert marker.is_file()


def test_pending_restore_validates_backup_id_and_existing_file(tmp_path, monkeypatch):
    workspace, backups, _, backup_id, backup = _prepare(tmp_path, monkeypatch)
    assert restore.write_pending_restore("../escape", workspace) is None
    assert restore.write_pending_restore(backup_id, workspace) is None
    _make_db(backup, "restored_state", "new")
    assert restore.write_pending_restore(backup_id, workspace) is not None


def test_cli_rejects_missing_and_invalid_backup(tmp_path, monkeypatch):
    workspace, _, _, _, backup = _prepare(tmp_path, monkeypatch)
    assert restore.main(["--backup", str(tmp_path / "missing.sqlite3")]) == 2
    backup.write_text("invalid", encoding="utf-8")
    assert restore.main(["--backup", str(backup)]) == 2
