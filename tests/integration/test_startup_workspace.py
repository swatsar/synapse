"""Startup, fresh workspace creation and legacy SQLite migration."""

from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation_store import SqliteInvocationStore


def test_main_app_starts_and_serves_status():
    from synapse.api.app import app

    with TestClient(app) as client:
        response = client.get("/api/v1/status")
        assert response.status_code == 200
        assert "router" in response.json()


def test_fresh_workspace_is_created_on_demand(tmp_path):
    workspace = tmp_path / "brand-new"
    workspace.mkdir()
    store = WorkspaceStore(workspace / ".synapse" / "workspace.sqlite3")
    session = store.create_session("new workspace")
    assert session["id"]
    assert store.list_sessions()

    ledger = SqliteInvocationStore(workspace / ".synapse" / "invocations.sqlite3")
    claim = ledger.claim(
        invocation_id="fresh-1",
        principal_id="local:operator",
        idempotency_key="fresh-key",
        action_key="test/action",
        fingerprint="fp",
    )
    assert claim.kind == "claimed"
    assert ledger.recover_stale() == []


def test_legacy_workspace_sqlite_is_migrated_in_place(tmp_path):
    db_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.executescript(
            """
            CREATE TABLE sessions(
                id TEXT PRIMARY KEY, title TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE tasks(
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                parent_task_id TEXT, approval_id TEXT,
                task TEXT NOT NULL, payload_json TEXT NOT NULL,
                status TEXT NOT NULL, success INTEGER, error TEXT,
                result_json TEXT, created_at TEXT NOT NULL,
                started_at TEXT, completed_at TEXT, duration_ms INTEGER
            );
            CREATE TABLE approvals(
                id TEXT PRIMARY KEY, task_id TEXT, action TEXT NOT NULL,
                risk_level INTEGER NOT NULL, details_json TEXT NOT NULL,
                status TEXT NOT NULL, created_at TEXT NOT NULL,
                decided_at TEXT, execution_task_id TEXT
            );
            INSERT INTO sessions(id,title,created_at,updated_at,archived)
                VALUES('s-legacy','legacy', '2024-01-01T00:00:00+00:00','2024-01-01T00:00:00+00:00',0);
            INSERT INTO tasks(id,session_id,task,payload_json,status,created_at)
                VALUES('t-legacy','s-legacy','old task','{}','completed','2024-01-01T00:00:00+00:00');
            """
        )

    store = WorkspaceStore(db_path)
    task = store.get_task("t-legacy")
    assert task is not None
    with sqlite3.connect(db_path) as db:
        task_columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
        approval_columns = {row[1] for row in db.execute("PRAGMA table_info(approvals)")}
    assert "idempotency_key" in task_columns
    assert "plan_hash" in approval_columns


def test_legacy_invocation_rows_become_interrupted_on_recovery(tmp_path):
    db_path = tmp_path / "legacy-invocations.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute(
            """
            CREATE TABLE invocations(
                invocation_id TEXT PRIMARY KEY, principal_id TEXT NOT NULL,
                idempotency_key TEXT, action_key TEXT NOT NULL,
                fingerprint TEXT NOT NULL, status TEXT NOT NULL,
                result_json TEXT, error TEXT, checkpoint_id TEXT,
                task_id TEXT, run_id TEXT, created_at TEXT NOT NULL,
                completed_at TEXT
            )
            """
        )
        db.execute(
            """
            INSERT INTO invocations(
                invocation_id, principal_id, idempotency_key, action_key,
                fingerprint, status, created_at
            ) VALUES('legacy-inv','local:operator','key-1','test/action','fp','running','2024-01-01T00:00:00+00:00')
            """
        )

    store = SqliteInvocationStore(db_path)
    recovered = store.recover_stale()

    assert [record.invocation_id for record in recovered] == ["legacy-inv"]
    row = store.get("legacy-inv")
    assert row is not None and row.status == "interrupted"
    assert row.owner_id is None  # legacy evidence gap is recorded honestly
