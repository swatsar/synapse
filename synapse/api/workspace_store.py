"""Durable local storage for conversations, task outcomes and progress events.

The UI store is deliberately separate from the agent's semantic memory. It uses
only the Python standard library and one short-lived SQLite connection per
operation, so requests and uvicorn worker threads never share a connection.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.core.plan_integrity import compute_plan_hash

PROTOCOL_VERSION = "1.0"


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class WorkspaceStore:
    def __init__(self, path: str | Path):
        self.path = str(Path(path).expanduser().resolve())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS owner_profiles (
                    owner_id TEXT PRIMARY KEY, display_name TEXT NOT NULL,
                    preferences_json TEXT NOT NULL, projects_json TEXT NOT NULL,
                    allowed_tools_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS personal_memories (
                    memory_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
                    memory_type TEXT NOT NULL, content TEXT NOT NULL,
                    provenance TEXT NOT NULL, source_identity TEXT NOT NULL,
                    source_context_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0.5,
                    verification_status TEXT NOT NULL DEFAULT 'unverified',
                    visibility TEXT NOT NULL DEFAULT 'private',
                    retention_policy TEXT NOT NULL DEFAULT 'session',
                    revision INTEGER NOT NULL DEFAULT 1,
                    superseded_by TEXT, deleted_at TEXT
                );
                CREATE INDEX IF NOT EXISTS personal_memories_owner
                    ON personal_memories(owner_id, memory_type, updated_at);
                CREATE TABLE IF NOT EXISTS personal_goals (
                    goal_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                    description TEXT NOT NULL, desired_outcome TEXT NOT NULL,
                    acceptance_criteria_json TEXT NOT NULL, constraints_json TEXT NOT NULL,
                    deadline TEXT, priority TEXT NOT NULL, status TEXT NOT NULL,
                    milestones_json TEXT NOT NULL, dependency_graph_json TEXT NOT NULL,
                    budget_usd REAL NOT NULL DEFAULT 0, progress REAL NOT NULL DEFAULT 0,
                    required_approvals_json TEXT NOT NULL, artifacts_json TEXT NOT NULL,
                    evidence_json TEXT NOT NULL, execution_generation INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS personal_goals_owner
                    ON personal_goals(owner_id, status, created_at);
                CREATE TABLE IF NOT EXISTS personal_goal_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    goal_id TEXT NOT NULL, event TEXT NOT NULL,
                    detail_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS project_analyses (
                    analysis_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL, tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL, target_dir TEXT NOT NULL,
                    snapshot_digest TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    memory_id TEXT, goal_id TEXT,
                    memory_invocation_id TEXT, goal_invocation_id TEXT,
                    result_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    UNIQUE(owner_id, snapshot_digest)
                );
                CREATE INDEX IF NOT EXISTS project_analyses_owner
                    ON project_analyses(owner_id, target_dir, created_at);
                CREATE TABLE IF NOT EXISTS project_analysis_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    analysis_id TEXT NOT NULL, event TEXT NOT NULL,
                    detail_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS coding_tasks (
                    task_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
                    analysis_id TEXT NOT NULL, issue_id TEXT,
                    stage TEXT NOT NULL, artifact_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS coding_tasks_owner
                    ON coding_tasks(owner_id, project_id, created_at);
                CREATE TABLE IF NOT EXISTS coding_task_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL, event TEXT NOT NULL,
                    detail_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS personal_datasets (
                    dataset_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL, version TEXT NOT NULL,
                    manifest_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    deleted_at TEXT
                );
                CREATE INDEX IF NOT EXISTS personal_datasets_owner
                    ON personal_datasets(owner_id, created_at);
                CREATE TABLE IF NOT EXISTS learning_goals (
                    goal_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL, contract_json TEXT NOT NULL,
                    status TEXT NOT NULL, progress REAL NOT NULL DEFAULT 0,
                    evidence_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS learning_goals_owner
                    ON learning_goals(owner_id, created_at);
                CREATE TABLE IF NOT EXISTS personal_adapters (
                    adapter_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL, base_hash TEXT NOT NULL,
                    dataset_hash TEXT NOT NULL, status TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 0,
                    artifact_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    archived INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    parent_task_id TEXT, approval_id TEXT,
                    task TEXT NOT NULL, payload_json TEXT NOT NULL,
                    status TEXT NOT NULL, success INTEGER, error TEXT,
                    result_json TEXT, created_at TEXT NOT NULL,
                    started_at TEXT, completed_at TEXT, duration_ms INTEGER,
                    idempotency_key TEXT,
                    FOREIGN KEY(session_id) REFERENCES sessions(id)
                );
                CREATE INDEX IF NOT EXISTS tasks_session ON tasks(session_id, created_at);
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                    role TEXT NOT NULL, content TEXT NOT NULL, task_id TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(id)
                );
                CREATE TABLE IF NOT EXISTS task_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL,
                    task_id TEXT NOT NULL, event TEXT NOT NULL, data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_session ON task_events(session_id, id);
                CREATE TABLE IF NOT EXISTS approvals (
                    id TEXT PRIMARY KEY, task_id TEXT, action TEXT NOT NULL,
                    risk_level INTEGER NOT NULL, details_json TEXT NOT NULL,
                    plan_hash TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL,
                    decided_at TEXT, execution_task_id TEXT
                );
                CREATE TABLE IF NOT EXISTS action_approvals (
                    id TEXT PRIMARY KEY, action_key TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, risk_level INTEGER NOT NULL,
                    details_json TEXT NOT NULL, status TEXT NOT NULL,
                    requested_by TEXT, created_at TEXT NOT NULL,
                    decided_at TEXT, consumed_at TEXT, invocation_id TEXT,
                    expires_at TEXT, principal_id TEXT, tenant_id TEXT,
                    workspace_id TEXT, manifest_version TEXT,
                    required_capabilities_json TEXT, decided_by TEXT,
                    credential_binding TEXT
                );
                CREATE INDEX IF NOT EXISTS action_approvals_status
                    ON action_approvals(action_key, status, created_at);
                CREATE TABLE IF NOT EXISTS agent_component_state (
                    component_id TEXT PRIMARY KEY, status TEXT NOT NULL,
                    config_json TEXT NOT NULL, started_at TEXT,
                    stopped_at TEXT, updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approval_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    approval_id TEXT NOT NULL, event TEXT NOT NULL,
                    detail_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS approval_events_approval
                    ON approval_events(approval_id, id);
            """)
            # Older databases predate plan-bound approvals; migrate in place.
            approval_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(approvals)").fetchall()
            }
            if "plan_hash" not in approval_columns:
                db.execute("ALTER TABLE approvals ADD COLUMN plan_hash TEXT")
            action_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(action_approvals)").fetchall()
            }
            for column in (
                "expires_at",
                "principal_id",
                "tenant_id",
                "workspace_id",
                "manifest_version",
                "required_capabilities_json",
                "decided_by",
                "credential_binding",
            ):
                if column not in action_columns:
                    db.execute(f"ALTER TABLE action_approvals ADD COLUMN {column} TEXT")
            goal_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(personal_goals)").fetchall()
            }
            if "execution_generation" not in goal_columns:
                db.execute(
                    "ALTER TABLE personal_goals ADD COLUMN execution_generation INTEGER NOT NULL DEFAULT 0"
                )
            task_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "idempotency_key" not in task_columns:
                db.execute("ALTER TABLE tasks ADD COLUMN idempotency_key TEXT")
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS tasks_idempotency ON tasks(session_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
            )
            analysis_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(project_analyses)").fetchall()
            }
            for column in ("project_id TEXT", "recipe_version TEXT", "workspace_path TEXT"):
                name = column.split()[0]
                if name not in analysis_columns:
                    db.execute(f"ALTER TABLE project_analyses ADD COLUMN {column}")
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS project_analyses_identity "
                "ON project_analyses(owner_id, project_id, snapshot_digest, recipe_version) "
                "WHERE project_id IS NOT NULL"
            )
            db.execute(
                "UPDATE tasks SET status='failed', success=0, error=?, completed_at=? "
                "WHERE status IN ('queued', 'running')",
                ("Execution interrupted by application restart", utc_now()),
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @staticmethod
    def _task(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json"))
        result = item.pop("result_json")
        item["result"] = json.loads(result) if result else None
        item["success"] = None if item["success"] is None else bool(item["success"])
        return item

    @staticmethod
    def _approval(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["details"] = json.loads(item.pop("details_json"))
        return item

    def create_session(self, title: str = "Новая задача") -> dict[str, Any]:
        now, session_id = utc_now(), new_id("session")
        with self._connect() as db:
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, 0)",
                (session_id, title, now, now),
            )
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None or row["archived"]:
                return None
            result = dict(row)
            result["task_count"] = db.execute(
                "SELECT COUNT(*) FROM tasks WHERE session_id=?",
                (session_id,),
            ).fetchone()[0]
            return result

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("""
                SELECT s.*, COUNT(t.id) AS task_count,
                    (SELECT status FROM tasks WHERE session_id=s.id ORDER BY created_at DESC LIMIT 1)
                    AS last_status
                FROM sessions s LEFT JOIN tasks t ON t.session_id=s.id
                WHERE s.archived=0 GROUP BY s.id ORDER BY s.updated_at DESC
            """).fetchall()
            return [dict(row) for row in rows]

    def update_session(self, session_id: str, title: str) -> dict[str, Any] | None:
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE sessions SET title=?, updated_at=? WHERE id=? AND archived=0",
                (title, utc_now(), session_id),
            )
            if not cursor.rowcount:
                return None
        return self.get_session(session_id)

    def archive_session(self, session_id: str) -> bool:
        with self._connect() as db:
            return bool(
                db.execute(
                    "UPDATE sessions SET archived=1, updated_at=? WHERE id=?",
                    (utc_now(), session_id),
                ).rowcount
            )

    def create_task(
        self,
        session_id: str,
        task: str,
        payload: dict[str, Any],
        *,
        task_id: str | None = None,
        parent_task_id: str | None = None,
        approval_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        task_id, now = task_id or new_id("task"), utc_now()
        with self._connect() as db:
            try:
                db.execute(
                    """
                    INSERT INTO tasks(id, session_id, parent_task_id, approval_id, task,
                        payload_json, status, created_at, idempotency_key) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                    (
                        task_id,
                        session_id,
                        parent_task_id,
                        approval_id,
                        task,
                        json.dumps(payload, ensure_ascii=False),
                        now,
                        idempotency_key,
                    ),
                )
            except sqlite3.IntegrityError:
                row = db.execute(
                    "SELECT id FROM tasks WHERE session_id=? AND idempotency_key=?",
                    (session_id, idempotency_key),
                ).fetchone()
                db.rollback()
                if row is None:
                    raise
                return self.get_task(row["id"])
            db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, session_id))
        return self.get_task(task_id)

    def find_task_by_idempotency(
        self, session_id: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT id FROM tasks WHERE session_id=? AND idempotency_key=?",
                (session_id, idempotency_key),
            ).fetchone()
        return self.get_task(row["id"]) if row else None

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            return self._task(row) if row else None

    def list_all_tasks(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM tasks ORDER BY created_at").fetchall()
            return [self._task(row) for row in rows]

    def list_tasks(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM tasks WHERE session_id=? ORDER BY created_at",
                (session_id,),
            ).fetchall()
            return [self._task(row) for row in rows]

    def update_task(self, task_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {
            "status",
            "success",
            "error",
            "started_at",
            "completed_at",
            "duration_ms",
            "approval_id",
        }
        values = []
        for key, value in fields.items():
            if key == "result":
                key, value = "result_json", json.dumps(value, ensure_ascii=False)
            elif key not in allowed:
                raise ValueError(f"Unsupported task field: {key}")
            else:
                value = int(value) if key == "success" and value is not None else value
            values.extend((key, value))
        assignments = ", ".join(f"{values[i]}=?" for i in range(0, len(values), 2))
        parameters = [values[i] for i in range(1, len(values), 2)]
        with self._connect() as db:
            db.execute(
                # Column names are allowlisted above. Values use placeholders.
                f"UPDATE tasks SET {assignments} WHERE id=?",  # nosec B608
                (*parameters, task_id),
            )
        return self.get_task(task_id)

    def add_message(
        self, session_id: str, role: str, content: str, task_id: str | None = None
    ) -> dict:
        message_id, now = new_id("message"), utc_now()
        with self._connect() as db:
            db.execute(
                "INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)",
                (message_id, session_id, role, content, task_id, now),
            )
            db.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, session_id))
        return {
            "id": message_id,
            "session_id": session_id,
            "role": role,
            "content": content,
            "task_id": task_id,
            "created_at": now,
        }

    def list_messages(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM messages WHERE session_id=? ORDER BY created_at", (session_id,)
            ).fetchall()
            return [dict(row) for row in rows]

    def add_event(self, session_id: str, task_id: str, event: str, data: dict[str, Any]) -> int:
        with self._connect() as db:
            cursor = db.execute(
                "INSERT INTO task_events(session_id, task_id, event, data_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (session_id, task_id, event, json.dumps(data, ensure_ascii=False), utc_now()),
            )
            return int(cursor.lastrowid)

    def list_events(self, session_id: str, after: int = 0) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM task_events WHERE session_id=? AND id>? ORDER BY id LIMIT 300",
                (session_id, after),
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "task_id": row["task_id"],
                    "event": row["event"],
                    "data": json.loads(row["data_json"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]

    def create_approval(self, task: dict[str, Any], risk_level: int) -> dict[str, Any]:
        approval_id, now = new_id("approval"), utc_now()
        result = task.get("result") or {}
        plan = result.get("plan") if isinstance(result, dict) else None
        plan_hash = compute_plan_hash(plan) if isinstance(plan, dict) else None
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO approvals(id, task_id, action, risk_level, details_json,
                    plan_hash, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
                (
                    approval_id,
                    task["id"],
                    task["task"],
                    risk_level,
                    json.dumps(task["payload"], ensure_ascii=False),
                    plan_hash,
                    now,
                ),
            )
            db.execute("UPDATE tasks SET approval_id=? WHERE id=?", (approval_id, task["id"]))
        return self.get_approval(approval_id)

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            return self._approval(row) if row else None

    def list_approvals(self, session_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT a.* FROM approvals a"
        parameters: tuple = ()
        if session_id:
            query += " JOIN tasks t ON t.id=a.task_id WHERE t.session_id=?"
            parameters = (session_id,)
        query += " ORDER BY a.created_at DESC"
        with self._connect() as db:
            return [self._approval(row) for row in db.execute(query, parameters).fetchall()]

    def decide_approval(
        self, approval_id: str, status: str, execution_task_id: str | None = None
    ) -> bool:
        with self._connect() as db:
            return bool(
                db.execute(
                    "UPDATE approvals SET status=?, decided_at=?, execution_task_id=? WHERE id=? AND status='pending'",
                    (status, utc_now(), execution_task_id, approval_id),
                ).rowcount
            )

    def link_approval_execution(self, approval_id: str, execution_task_id: str) -> bool:
        """Record the actual retry after the one-time approval has been claimed."""
        with self._connect() as db:
            return bool(
                db.execute(
                    "UPDATE approvals SET execution_task_id=? WHERE id=? AND status='approved' "
                    "AND execution_task_id IS NULL",
                    (execution_task_id, approval_id),
                ).rowcount
            )

    # ------------------------------------------------------------------
    # Action approvals: bound to the exact action key and parameter
    # fingerprint. These are separate from task-plan approvals because a
    # platform action has no plan to review and no task row to attach to.
    # ------------------------------------------------------------------
    @staticmethod
    def _action_approval(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["details"] = json.loads(item.pop("details_json"))
        raw_caps = item.pop("required_capabilities_json", None)
        item["required_capabilities"] = json.loads(raw_caps) if raw_caps else []
        return item

    @staticmethod
    def _approval_event(
        db: sqlite3.Connection, approval_id: str, event: str, detail: dict[str, Any]
    ) -> None:
        db.execute(
            "INSERT INTO approval_events(approval_id, event, detail_json, created_at) "
            "VALUES (?,?,?,?)",
            (
                approval_id,
                event,
                json.dumps(detail or {}, ensure_ascii=False, default=str),
                utc_now(),
            ),
        )

    def approval_events(self, approval_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT event, detail_json, created_at FROM approval_events "
                "WHERE approval_id=? ORDER BY id",
                (approval_id,),
            ).fetchall()
        return [
            {
                "event": row["event"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def create_action_approval(
        self,
        *,
        action_key: str,
        fingerprint: str,
        risk_level: int,
        details: dict[str, Any] | None = None,
        requested_by: str | None = None,
        principal_id: str | None = None,
        tenant_id: str | None = None,
        workspace_id: str | None = None,
        manifest_version: str | None = None,
        required_capabilities: tuple[str, ...] | list[str] = (),
        expires_at: str | None = None,
        credential_binding: str | None = None,
    ) -> dict[str, Any]:
        approval_id, now = new_id("approval"), utc_now()
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO action_approvals(
                    id, action_key, fingerprint, risk_level, details_json,
                    status, requested_by, created_at, expires_at, principal_id,
                    tenant_id, workspace_id, manifest_version,
                    required_capabilities_json, credential_binding
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    action_key,
                    fingerprint,
                    int(risk_level),
                    json.dumps(details or {}, ensure_ascii=False, default=str),
                    requested_by,
                    now,
                    expires_at,
                    principal_id,
                    tenant_id,
                    workspace_id,
                    manifest_version,
                    json.dumps(list(required_capabilities)),
                    credential_binding,
                ),
            )
            self._approval_event(
                db,
                approval_id,
                "approval_requested",
                {
                    "action_key": action_key,
                    "risk_level": int(risk_level),
                    "fingerprint": fingerprint,
                    "principal_id": principal_id,
                    "tenant_id": tenant_id,
                },
            )
            row = db.execute("SELECT * FROM action_approvals WHERE id=?", (approval_id,)).fetchone()
        return self._action_approval(row)

    def get_action_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM action_approvals WHERE id=?", (approval_id,)).fetchone()
        return self._action_approval(row) if row else None

    def list_action_approvals(self, status: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM action_approvals"
        parameters: tuple = ()
        if status:
            query += " WHERE status=?"
            parameters = (status,)
        query += " ORDER BY created_at DESC"
        with self._connect() as db:
            rows = db.execute(query, parameters).fetchall()
        return [self._action_approval(row) for row in rows]

    def decide_action_approval(
        self, approval_id: str, approved: bool, decided_by: str | None = None
    ) -> bool:
        """Move a pending, unexpired approval to approved/rejected exactly once."""
        status = "approved" if approved else "rejected"
        now = utc_now()
        with self._connect() as db:
            updated = db.execute(
                "UPDATE action_approvals SET status=?, decided_at=?, decided_by=? "
                "WHERE id=? AND status='pending' "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (status, now, decided_by, approval_id, now),
            ).rowcount
            if updated:
                self._approval_event(
                    db,
                    approval_id,
                    "approval_approved" if approved else "approval_rejected",
                    {"decided_by": decided_by, "status": status},
                )
            return bool(updated)

    def consume_action_approval(
        self,
        approval_id: str,
        fingerprint: str,
        invocation_id: str,
        *,
        principal_id: str | None = None,
    ) -> bool:
        """Atomically consume an approved, matching, unexpired approval.

        Fingerprint, principal binding and expiry are checked inside the UPDATE
        so two concurrent invocations cannot both observe an approved row and
        race to execute the same side effect.
        """
        now = utc_now()
        with self._connect() as db:
            updated = db.execute(
                "UPDATE action_approvals SET status='consumed', consumed_at=?, "
                "invocation_id=? WHERE id=? AND status='approved' "
                "AND fingerprint=? AND consumed_at IS NULL "
                "AND (expires_at IS NULL OR expires_at > ?) "
                "AND (principal_id IS NULL OR principal_id=?)",
                (
                    now,
                    invocation_id,
                    approval_id,
                    fingerprint,
                    now,
                    principal_id,
                ),
            ).rowcount
            if updated:
                self._approval_event(
                    db,
                    approval_id,
                    "approval_consumed",
                    {"invocation_id": invocation_id, "principal_id": principal_id},
                )
            return bool(updated)

    # ------------------------------------------------------------------
    # Durable lifecycle state for embedded agent components
    # ------------------------------------------------------------------
    def get_agent_component(self, component_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM agent_component_state WHERE component_id=?",
                (component_id,),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["config"] = json.loads(item.pop("config_json") or "{}")
        return item

    def list_agent_components(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM agent_component_state ORDER BY component_id"
            ).fetchall()
        return [
            {
                **dict(row),
                "config": json.loads(row["config_json"] or "{}"),
            }
            for row in rows
        ]

    def set_agent_component(
        self,
        component_id: str,
        status: str,
        config: dict[str, Any] | None = None,
        *,
        started_at: str | None = None,
        stopped_at: str | None = None,
    ) -> dict[str, Any]:
        existing = self.get_agent_component(component_id) or {}
        payload = config if config is not None else existing.get("config", {})
        now = utc_now()
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO agent_component_state(
                    component_id, status, config_json, started_at, stopped_at, updated_at
                ) VALUES (?,?,?,?,?,?)
                ON CONFLICT(component_id) DO UPDATE SET
                    status=excluded.status, config_json=excluded.config_json,
                    started_at=excluded.started_at, stopped_at=excluded.stopped_at,
                    updated_at=excluded.updated_at
                """,
                (
                    component_id,
                    status,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    started_at or existing.get("started_at"),
                    stopped_at or existing.get("stopped_at"),
                    now,
                ),
            )
        return self.get_agent_component(component_id)

    # ------------------------------------------------------------------
    # Personal AI: owner profile and long-horizon goals
    # ------------------------------------------------------------------
    @staticmethod
    def _profile(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for key in ("preferences", "projects", "allowed_tools"):
            default = "{}" if key == "preferences" else "[]"
            item[key] = json.loads(item.pop(f"{key}_json") or default)
        return item

    def get_owner_profile(self, owner_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM owner_profiles WHERE owner_id=?", (owner_id,)
            ).fetchone()
        return self._profile(row) if row else None

    def upsert_owner_profile(
        self,
        owner_id: str,
        *,
        display_name: str,
        preferences: dict[str, Any] | None = None,
        projects: list[str] | None = None,
        allowed_tools: list[str] | None = None,
    ) -> dict[str, Any]:
        existing = self.get_owner_profile(owner_id) or {}
        now = utc_now()
        payload = {
            "display_name": display_name or existing.get("display_name") or owner_id,
            "preferences": (
                preferences if preferences is not None else existing.get("preferences", {})
            ),
            "projects": projects if projects is not None else existing.get("projects", []),
            "allowed_tools": (
                allowed_tools if allowed_tools is not None else existing.get("allowed_tools", [])
            ),
        }
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO owner_profiles(owner_id,display_name,preferences_json,
                    projects_json,allowed_tools_json,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(owner_id) DO UPDATE SET
                    display_name=excluded.display_name,
                    preferences_json=excluded.preferences_json,
                    projects_json=excluded.projects_json,
                    allowed_tools_json=excluded.allowed_tools_json,
                    updated_at=excluded.updated_at
                """,
                (
                    owner_id,
                    payload["display_name"],
                    json.dumps(payload["preferences"], sort_keys=True),
                    json.dumps(payload["projects"]),
                    json.dumps(payload["allowed_tools"]),
                    existing.get("created_at", now),
                    now,
                ),
            )
        return self.get_owner_profile(owner_id)

    @staticmethod
    def _memory(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        item["source_context"] = json.loads(item.pop("source_context_json") or "{}")
        return item

    @staticmethod
    def _tokenize(value: str) -> set[str]:
        import re

        return {token.lower() for token in re.findall(r"[A-Za-zА-Яа-яЁё0-9]{3,}", value or "")}

    def create_personal_memory(self, record: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        item = {
            "memory_id": record["memory_id"],
            "owner_id": record["owner_id"],
            "tenant_id": record["tenant_id"],
            "workspace_id": record.get("workspace_id", ""),
            "memory_type": record.get("memory_type", "semantic"),
            "content": str(record.get("content", "")).strip(),
            "provenance": record.get("provenance", "agent_inferred"),
            "source_identity": record.get("source_identity", "unknown"),
            "source_context": record.get("source_context") or {},
            "confidence": float(record.get("confidence", 0.5)),
            "verification_status": record.get("verification_status", "unverified"),
            "visibility": record.get("visibility", "private"),
            "retention_policy": record.get("retention_policy", "session"),
            "revision": 1,
            "superseded_by": None,
            "deleted_at": None,
            "created_at": now,
            "updated_at": now,
        }
        if not item["content"]:
            raise ValueError("memory content is required")
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO personal_memories(memory_id,owner_id,tenant_id,workspace_id,
                    memory_type,content,provenance,source_identity,source_context_json,
                    created_at,updated_at,confidence,verification_status,visibility,
                    retention_policy,revision,superseded_by,deleted_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    item["memory_id"],
                    item["owner_id"],
                    item["tenant_id"],
                    item["workspace_id"],
                    item["memory_type"],
                    item["content"],
                    item["provenance"],
                    item["source_identity"],
                    json.dumps(item["source_context"], ensure_ascii=False),
                    now,
                    now,
                    item["confidence"],
                    item["verification_status"],
                    item["visibility"],
                    item["retention_policy"],
                    item["revision"],
                    None,
                    None,
                ),
            )
        return item

    def get_personal_memory(
        self, memory_id: str, owner_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._connect() as db:
            if owner_id:
                row = db.execute(
                    "SELECT * FROM personal_memories WHERE memory_id=? AND owner_id=? "
                    "AND deleted_at IS NULL",
                    (memory_id, owner_id),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM personal_memories WHERE memory_id=? AND deleted_at IS NULL",
                    (memory_id,),
                ).fetchone()
        return self._memory(row) if row else None

    def list_personal_memories(
        self,
        owner_id: str,
        *,
        memory_type: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["owner_id=?", "deleted_at IS NULL"]
        values: list[Any] = [owner_id]
        if memory_type:
            clauses.append("memory_type=?")
            values.append(memory_type)
        if workspace_id:
            clauses.append("workspace_id=?")
            values.append(workspace_id)
        values.append(limit)
        with self._connect() as db:
            rows = db.execute(
                # Only fixed predicates are joined. All values are bound.
                "SELECT * FROM personal_memories WHERE "
                + " AND ".join(clauses)  # nosec B608
                + " ORDER BY updated_at DESC LIMIT ?",
                values,
            ).fetchall()
        return [self._memory(row) for row in rows]

    def search_personal_memories(
        self,
        owner_id: str,
        query: str,
        *,
        memory_type: str | None = None,
        workspace_id: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        candidates = self.list_personal_memories(
            owner_id, memory_type=memory_type, workspace_id=workspace_id, limit=1000
        )
        terms = self._tokenize(query)
        if not terms:
            return candidates[:limit]
        weights = {
            "user_explicit": 3.0,
            "user_confirmed": 2.5,
            "tool_observed": 2.0,
            "imported": 1.5,
            "generated_summary": 1.2,
            "agent_inferred": 1.0,
        }
        scored = []
        for item in candidates:
            hits = self._tokenize(item["content"])
            overlap = terms & hits
            if not overlap:
                continue
            score = len(overlap) * weights.get(item["provenance"], 1.0)
            score *= item["confidence"]
            scored.append((score, item))
        scored.sort(key=lambda pair: (-pair[0], pair[1]["updated_at"]), reverse=False)
        return [item for _, item in scored[:limit]]

    def update_personal_memory(
        self, memory_id: str, owner_id: str, patch: dict[str, Any]
    ) -> dict[str, Any] | None:
        current = self.get_personal_memory(memory_id, owner_id)
        if current is None:
            return None
        allowed = {
            "content",
            "confidence",
            "verification_status",
            "visibility",
            "retention_policy",
            "memory_type",
            "provenance",
            "source_context",
        }
        updates = {key: value for key, value in patch.items() if key in allowed}
        if not updates:
            return current
        superseded = current["memory_id"]
        replacement_id = new_id("mem")
        replacement = {
            **current,
            **updates,
            "memory_id": replacement_id,
            "revision": current["revision"] + 1,
            "source_context": updates.get("source_context", current["source_context"]),
            "created_at": current["created_at"],
            "updated_at": utc_now(),
        }
        with self._connect() as db:
            self._memory_insert(db, replacement)
            db.execute(
                "UPDATE personal_memories SET deleted_at=?, superseded_by=? WHERE memory_id=?",
                (replacement["updated_at"], replacement_id, superseded),
            )
        return self.get_personal_memory(replacement_id, owner_id)

    @staticmethod
    def _memory_insert(db: sqlite3.Connection, item: dict[str, Any]) -> None:
        db.execute(
            """
            INSERT INTO personal_memories(memory_id,owner_id,tenant_id,workspace_id,
                memory_type,content,provenance,source_identity,source_context_json,
                created_at,updated_at,confidence,verification_status,visibility,
                retention_policy,revision,superseded_by,deleted_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                item["memory_id"],
                item["owner_id"],
                item["tenant_id"],
                item["workspace_id"],
                item["memory_type"],
                item["content"],
                item["provenance"],
                item["source_identity"],
                json.dumps(item["source_context"], ensure_ascii=False),
                item["created_at"],
                item["updated_at"],
                item["confidence"],
                item["verification_status"],
                item["visibility"],
                item["retention_policy"],
                item["revision"],
                None,
                None,
            ),
        )

    def delete_personal_memory(self, memory_id: str, owner_id: str) -> bool:
        with self._connect() as db:
            updated = db.execute(
                "UPDATE personal_memories SET deleted_at=? WHERE memory_id=? AND owner_id=? "
                "AND deleted_at IS NULL",
                (utc_now(), memory_id, owner_id),
            ).rowcount
        return bool(updated)

    def export_personal_memories(self, owner_id: str) -> dict[str, Any]:
        records = self.list_personal_memories(owner_id, limit=10000)
        return {
            "schema_version": "1.0",
            "owner_id": owner_id,
            "exported_at": utc_now(),
            "count": len(records),
            "memories": records,
            "protocol_version": PROTOCOL_VERSION,
        }

    @staticmethod
    def _goal(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for key in (
            "acceptance_criteria",
            "constraints",
            "milestones",
            "dependency_graph",
            "required_approvals",
            "artifacts",
            "evidence",
        ):
            item[key] = json.loads(item.pop(f"{key}_json") or "[]")
        return item

    def create_personal_goal(self, goal: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        record = {
            "goal_id": goal["goal_id"],
            "owner_id": goal["owner_id"],
            "description": goal["description"],
            "desired_outcome": goal.get("desired_outcome", ""),
            "acceptance_criteria": goal.get("acceptance_criteria", []),
            "constraints": goal.get("constraints", []),
            "deadline": goal.get("deadline"),
            "priority": goal.get("priority", "medium"),
            "status": goal.get("status", "planned"),
            "milestones": goal.get("milestones", []),
            "dependency_graph": goal.get("dependency_graph", {}),
            "budget_usd": float(goal.get("budget_usd", 0)),
            "progress": 0.0,
            "required_approvals": goal.get("required_approvals", []),
            "artifacts": [],
            "evidence": [],
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
            "execution_generation": 0,
        }
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO personal_goals(goal_id,owner_id,description,desired_outcome,
                    acceptance_criteria_json,constraints_json,deadline,priority,status,
                    milestones_json,dependency_graph_json,budget_usd,progress,
                    required_approvals_json,artifacts_json,evidence_json,execution_generation,
                    created_at,updated_at,completed_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    record["goal_id"],
                    record["owner_id"],
                    record["description"],
                    record["desired_outcome"],
                    json.dumps(record["acceptance_criteria"]),
                    json.dumps(record["constraints"]),
                    record["deadline"],
                    record["priority"],
                    record["status"],
                    json.dumps(record["milestones"]),
                    json.dumps(record["dependency_graph"], sort_keys=True),
                    record["budget_usd"],
                    record["progress"],
                    json.dumps(record["required_approvals"]),
                    json.dumps(record["artifacts"]),
                    json.dumps(record["evidence"]),
                    record["execution_generation"],
                    now,
                    now,
                    None,
                ),
            )
            db.execute(
                "INSERT INTO personal_goal_events(goal_id,event,detail_json,created_at) "
                "VALUES (?,?,?,?)",
                (
                    record["goal_id"],
                    "goal_created",
                    json.dumps({"owner_id": record["owner_id"]}),
                    now,
                ),
            )
        return record

    def get_personal_goal(self, goal_id: str, owner_id: str | None = None) -> dict[str, Any] | None:
        with self._connect() as db:
            if owner_id:
                row = db.execute(
                    "SELECT * FROM personal_goals WHERE goal_id=? AND owner_id=?",
                    (goal_id, owner_id),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM personal_goals WHERE goal_id=?", (goal_id,)
                ).fetchone()
        return self._goal(row) if row else None

    def list_personal_goals(self, owner_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM personal_goals WHERE owner_id=? ORDER BY created_at DESC",
                (owner_id,),
            ).fetchall()
        return [self._goal(row) for row in rows]

    def update_personal_goal(
        self, goal_id: str, owner_id: str, patch: dict[str, Any], event: str
    ) -> dict[str, Any] | None:
        current = self.get_personal_goal(goal_id, owner_id)
        if current is None:
            return None
        allowed = {
            "status",
            "progress",
            "budget_usd",
            "milestones",
            "evidence",
            "artifacts",
            "desired_outcome",
            "acceptance_criteria",
            "execution_generation",
        }
        updates = {key: value for key, value in patch.items() if key in allowed}
        json_fields = {"milestones", "evidence", "artifacts", "acceptance_criteria"}
        assignments = []
        values: list[Any] = []
        for key, value in updates.items():
            assignments.append(f"{key}_json=?" if key in json_fields else f"{key}=?")
            values.append(json.dumps(value) if key in json_fields else value)
        now = utc_now()
        assignments.extend(["updated_at=?"])
        values.append(now)
        if updates.get("status") in {"completed", "cancelled", "failed"}:
            assignments.append("completed_at=?")
            values.append(now)
        values.extend([goal_id, owner_id])
        with self._connect() as db:
            db.execute(
                # Column names are allowlisted above. Values use placeholders.
                f"UPDATE personal_goals SET {','.join(assignments)} WHERE goal_id=? AND owner_id=?",  # nosec B608
                values,
            )
            db.execute(
                "INSERT INTO personal_goal_events(goal_id,event,detail_json,created_at) "
                "VALUES (?,?,?,?)",
                (goal_id, event, json.dumps(patch, default=str), now),
            )
        return self.get_personal_goal(goal_id, owner_id)

    def personal_goal_events(self, goal_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT event,detail_json,created_at FROM personal_goal_events "
                "WHERE goal_id=? ORDER BY id",
                (goal_id,),
            ).fetchall()
        return [
            {
                "event": row["event"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Durable project-analysis workflow state. This is bookkeeping in the
    # existing workspace store, not a second task engine: execution still
    # happens only through InvocationService.
    # ------------------------------------------------------------------
    @staticmethod
    def _analysis(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for key in ("snapshot", "result"):
            item[key] = json.loads(item.pop(f"{key}_json"))
        return item

    def create_project_analysis(self, record: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        item = {
            "analysis_id": record["analysis_id"],
            "owner_id": record["owner_id"],
            "tenant_id": record["tenant_id"],
            "workspace_id": record["workspace_id"],
            "target_dir": record["target_dir"],
            "snapshot_digest": record["snapshot_digest"],
            "project_id": record.get("project_id"),
            "recipe_version": record.get("recipe_version"),
            "workspace_path": record.get("workspace_path", ""),
            "snapshot": record.get("snapshot") or {},
            "status": record.get("status", "scanning"),
            "memory_id": record.get("memory_id"),
            "goal_id": record.get("goal_id"),
            "memory_invocation_id": record.get("memory_invocation_id"),
            "goal_invocation_id": record.get("goal_invocation_id"),
            "result": record.get("result") or {},
            "error": record.get("error"),
            "created_at": now,
            "updated_at": now,
        }
        with self._connect() as db:
            db.execute(
                """
                INSERT OR IGNORE INTO project_analyses(
                    analysis_id,owner_id,tenant_id,workspace_id,target_dir,
                    snapshot_digest,project_id,recipe_version,workspace_path,
                    snapshot_json,status,memory_id,goal_id,
                    memory_invocation_id,goal_invocation_id,result_json,error,
                    created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    item["analysis_id"],
                    item["owner_id"],
                    item["tenant_id"],
                    item["workspace_id"],
                    item["target_dir"],
                    item["snapshot_digest"],
                    item["project_id"],
                    item["recipe_version"],
                    item["workspace_path"],
                    json.dumps(item["snapshot"], sort_keys=True, ensure_ascii=False),
                    item["status"],
                    item["memory_id"],
                    item["goal_id"],
                    item["memory_invocation_id"],
                    item["goal_invocation_id"],
                    json.dumps(item["result"], sort_keys=True, ensure_ascii=False),
                    item["error"],
                    now,
                    now,
                ),
            )
            inserted = db.total_changes > 0
            if inserted:
                db.execute(
                    "INSERT INTO project_analysis_events(analysis_id,event,detail_json,created_at) "
                    "VALUES (?,?,?,?)",
                    (
                        item["analysis_id"],
                        "analysis_created",
                        json.dumps({"digest": item["snapshot_digest"]}),
                        now,
                    ),
                )
        return item if inserted else self.get_project_analysis(record["analysis_id"])

    def get_project_analysis(self, analysis_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM project_analyses WHERE analysis_id=?", (analysis_id,)
            ).fetchone()
        return self._analysis(row) if row else None

    def get_project_analysis_by_snapshot(
        self, owner_id: str, snapshot_digest: str
    ) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM project_analyses WHERE owner_id=? AND snapshot_digest=?",
                (owner_id, snapshot_digest),
            ).fetchone()
        return self._analysis(row) if row else None

    def latest_project_analysis(self, owner_id: str, target_dir: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM project_analyses WHERE owner_id=? AND target_dir=? "
                "ORDER BY created_at DESC LIMIT 1",
                (owner_id, target_dir),
            ).fetchone()
        return self._analysis(row) if row else None

    def list_project_analyses(
        self, owner_id: str, target_dir: str | None = None
    ) -> list[dict[str, Any]]:
        with self._connect() as db:
            if target_dir:
                rows = db.execute(
                    "SELECT * FROM project_analyses WHERE owner_id=? AND target_dir=? "
                    "ORDER BY created_at DESC",
                    (owner_id, target_dir),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM project_analyses WHERE owner_id=? ORDER BY created_at DESC",
                    (owner_id,),
                ).fetchall()
        return [self._analysis(row) for row in rows]

    def update_project_analysis(
        self, analysis_id: str, patch: dict[str, Any], event: str
    ) -> dict[str, Any] | None:
        allowed = {
            "snapshot",
            "status",
            "memory_id",
            "goal_id",
            "memory_invocation_id",
            "goal_invocation_id",
            "result",
            "error",
        }
        updates = {key: value for key, value in patch.items() if key in allowed}
        json_fields = {"snapshot", "result"}
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in updates.items():
            assignments.append(f"{key}_json=?" if key in json_fields else f"{key}=?")
            values.append(
                json.dumps(value, sort_keys=True, ensure_ascii=False)
                if key in json_fields
                else value
            )
        now = utc_now()
        assignments.append("updated_at=?")
        values.append(now)
        values.append(analysis_id)
        with self._connect() as db:
            db.execute(
                # Column names are allowlisted above. Values use placeholders.
                f"UPDATE project_analyses SET {','.join(assignments)} WHERE analysis_id=?",  # nosec B608
                values,
            )
            db.execute(
                "INSERT INTO project_analysis_events(analysis_id,event,detail_json,created_at) "
                "VALUES (?,?,?,?)",
                (analysis_id, event, json.dumps(patch, default=str), now),
            )
        return self.get_project_analysis(analysis_id)

    def project_analysis_events(self, analysis_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT event,detail_json,created_at FROM project_analysis_events "
                "WHERE analysis_id=? ORDER BY id",
                (analysis_id,),
            ).fetchall()
        return [
            {
                "event": row["event"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Owner-scoped personal training datasets and adapters.
    # ------------------------------------------------------------------
    def create_personal_dataset(self, record: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        item = {
            "dataset_id": record["dataset_id"],
            "owner_id": record["owner_id"],
            "tenant_id": record["tenant_id"],
            "version": record.get("version", "1"),
            "manifest": record["manifest"],
            "created_at": now,
            "updated_at": now,
            "deleted_at": None,
        }
        with self._connect() as db:
            try:
                db.execute(
                    "INSERT INTO personal_datasets(dataset_id,owner_id,tenant_id,version,"
                    "manifest_json,created_at,updated_at,deleted_at) VALUES (?,?,?,?,?,?,?,NULL)",
                    (
                        item["dataset_id"],
                        item["owner_id"],
                        item["tenant_id"],
                        item["version"],
                        json.dumps(item["manifest"], ensure_ascii=False),
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("dataset id already exists") from exc
        return item

    def get_personal_dataset(self, dataset_id: str, owner_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM personal_datasets WHERE dataset_id=? AND owner_id=? "
                "AND deleted_at IS NULL",
                (dataset_id, owner_id),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["manifest"] = json.loads(item.pop("manifest_json"))
        return item

    def list_personal_datasets(self, owner_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM personal_datasets WHERE owner_id=? AND deleted_at IS NULL "
                "ORDER BY created_at DESC",
                (owner_id,),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["manifest"] = json.loads(item.pop("manifest_json"))
            out.append(item)
        return out

    def update_personal_dataset(
        self, dataset_id: str, owner_id: str, manifest: dict[str, Any]
    ) -> dict[str, Any] | None:
        current = self.get_personal_dataset(dataset_id, owner_id)
        if current is None:
            return None
        with self._connect() as db:
            db.execute(
                "UPDATE personal_datasets SET manifest_json=?, version=?, updated_at=? "
                "WHERE dataset_id=? AND owner_id=?",
                (
                    json.dumps(manifest, ensure_ascii=False),
                    str(int(current["version"]) + 1),
                    utc_now(),
                    dataset_id,
                    owner_id,
                ),
            )
        return self.get_personal_dataset(dataset_id, owner_id)

    def delete_personal_dataset(self, dataset_id: str, owner_id: str) -> bool:
        with self._connect() as db:
            return bool(
                db.execute(
                    "UPDATE personal_datasets SET deleted_at=? WHERE dataset_id=? AND owner_id=? "
                    "AND deleted_at IS NULL",
                    (utc_now(), dataset_id, owner_id),
                ).rowcount
            )

    def create_learning_goal(self, record: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        item = {
            "goal_id": record["goal_id"],
            "owner_id": record["owner_id"],
            "tenant_id": record["tenant_id"],
            "contract": record["contract"],
            "status": record.get("status", "planned"),
            "progress": 0.0,
            "evidence": [],
            "created_at": now,
            "updated_at": now,
        }
        with self._connect() as db:
            try:
                db.execute(
                    "INSERT INTO learning_goals(goal_id,owner_id,tenant_id,contract_json,"
                    "status,progress,evidence_json,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        item["goal_id"],
                        item["owner_id"],
                        item["tenant_id"],
                        json.dumps(item["contract"], ensure_ascii=False),
                        item["status"],
                        0.0,
                        "[]",
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("learning goal already exists") from exc
        return item

    def get_learning_goal(self, goal_id: str, owner_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM learning_goals WHERE goal_id=? AND owner_id=?",
                (goal_id, owner_id),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["contract"] = json.loads(item.pop("contract_json"))
        item["evidence"] = json.loads(item.pop("evidence_json"))
        return item

    def list_learning_goals(self, owner_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM learning_goals WHERE owner_id=? ORDER BY created_at DESC",
                (owner_id,),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["contract"] = json.loads(item.pop("contract_json"))
            item["evidence"] = json.loads(item.pop("evidence_json"))
            out.append(item)
        return out

    def update_learning_goal(
        self,
        goal_id: str,
        owner_id: str,
        status: str,
        progress: float,
        evidence_item: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        current = self.get_learning_goal(goal_id, owner_id)
        if current is None:
            return None
        evidence = list(current["evidence"])
        if evidence_item is not None:
            evidence.append(evidence_item)
        with self._connect() as db:
            db.execute(
                "UPDATE learning_goals SET status=?, progress=?, evidence_json=?, "
                "updated_at=? WHERE goal_id=? AND owner_id=?",
                (
                    status,
                    float(progress),
                    json.dumps(evidence, ensure_ascii=False),
                    utc_now(),
                    goal_id,
                    owner_id,
                ),
            )
        return self.get_learning_goal(goal_id, owner_id)

    def create_personal_adapter(self, record: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        item = {
            "adapter_id": record["adapter_id"],
            "owner_id": record["owner_id"],
            "tenant_id": record["tenant_id"],
            "base_hash": record["base_hash"],
            "dataset_hash": record["dataset_hash"],
            "status": record.get("status", "candidate"),
            "active": 0,
            "artifact": record["artifact"],
            "created_at": now,
            "updated_at": now,
        }
        with self._connect() as db:
            db.execute(
                "INSERT INTO personal_adapters(adapter_id,owner_id,tenant_id,base_hash,"
                "dataset_hash,status,active,artifact_json,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    item["adapter_id"],
                    item["owner_id"],
                    item["tenant_id"],
                    item["base_hash"],
                    item["dataset_hash"],
                    item["status"],
                    0,
                    json.dumps(item["artifact"], ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return item

    def get_personal_adapter(self, adapter_id: str, owner_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM personal_adapters WHERE adapter_id=? AND owner_id=?",
                (adapter_id, owner_id),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["artifact"] = json.loads(item.pop("artifact_json"))
        return item

    def list_personal_adapters(self, owner_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM personal_adapters WHERE owner_id=? ORDER BY created_at DESC",
                (owner_id,),
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["artifact"] = json.loads(item.pop("artifact_json"))
            out.append(item)
        return out

    def activate_personal_adapter(self, adapter_id: str, owner_id: str) -> dict[str, Any] | None:
        item = self.get_personal_adapter(adapter_id, owner_id)
        if item is None or item["status"] not in {"personal_active", "personal_release_eligible"}:
            return None
        with self._connect() as db:
            db.execute("UPDATE personal_adapters SET active=0 WHERE owner_id=?", (owner_id,))
            db.execute(
                "UPDATE personal_adapters SET active=1, status='personal_active', updated_at=? "
                "WHERE adapter_id=? AND owner_id=?",
                (utc_now(), adapter_id, owner_id),
            )
        return self.get_personal_adapter(adapter_id, owner_id)

    def active_personal_adapter(self, owner_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT adapter_id FROM personal_adapters WHERE owner_id=? AND active=1 LIMIT 1",
                (owner_id,),
            ).fetchone()
        return self.get_personal_adapter(row["adapter_id"], owner_id) if row else None

    # ------------------------------------------------------------------
    # Durable coding workflow state (bookkeeping only; execution stays in the
    # InvocationService and the existing patch executor).
    # ------------------------------------------------------------------
    def create_coding_task(self, record: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        item = {
            "task_id": record["task_id"],
            "owner_id": record["owner_id"],
            "tenant_id": record["tenant_id"],
            "project_id": record["project_id"],
            "analysis_id": record["analysis_id"],
            "issue_id": record.get("issue_id"),
            "stage": record.get("stage", "planned"),
            "artifact": record.get("artifact") or {},
            "error": record.get("error"),
            "created_at": now,
            "updated_at": now,
        }
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO coding_tasks(task_id,owner_id,tenant_id,project_id,"
                "analysis_id,issue_id,stage,artifact_json,error,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    item["task_id"],
                    item["owner_id"],
                    item["tenant_id"],
                    item["project_id"],
                    item["analysis_id"],
                    item["issue_id"],
                    item["stage"],
                    json.dumps(item["artifact"], sort_keys=True, ensure_ascii=False),
                    item["error"],
                    now,
                    now,
                ),
            )
            if db.total_changes > 0:
                db.execute(
                    "INSERT INTO coding_task_events(task_id,event,detail_json,created_at) "
                    "VALUES (?,?,?,?)",
                    (item["task_id"], "task_created", json.dumps({"stage": item["stage"]}), now),
                )
        return self.get_coding_task(item["task_id"]) or item

    def get_coding_task(self, task_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM coding_tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["artifact"] = json.loads(item.pop("artifact_json"))
        return item

    def list_coding_tasks(
        self, owner_id: str, project_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self._connect() as db:
            if project_id:
                rows = db.execute(
                    "SELECT * FROM coding_tasks WHERE owner_id=? AND project_id=? "
                    "ORDER BY created_at DESC",
                    (owner_id, project_id),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM coding_tasks WHERE owner_id=? ORDER BY created_at DESC",
                    (owner_id,),
                ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["artifact"] = json.loads(item.pop("artifact_json"))
            items.append(item)
        return items

    def update_coding_task(
        self, task_id: str, patch: dict[str, Any], event: str
    ) -> dict[str, Any] | None:
        allowed = {"issue_id", "stage", "artifact", "error"}
        updates = {key: value for key, value in patch.items() if key in allowed}
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in updates.items():
            if key == "artifact":
                assignments.append("artifact_json=?")
                values.append(json.dumps(value, sort_keys=True, ensure_ascii=False))
            else:
                assignments.append(f"{key}=?")
                values.append(value)
        now = utc_now()
        assignments.append("updated_at=?")
        values.append(now)
        values.append(task_id)
        with self._connect() as db:
            db.execute(
                # Column names are allowlisted above. Values use placeholders.
                f"UPDATE coding_tasks SET {','.join(assignments)} WHERE task_id=?",  # nosec B608
                values,
            )
            db.execute(
                "INSERT INTO coding_task_events(task_id,event,detail_json,created_at) "
                "VALUES (?,?,?,?)",
                (task_id, event, json.dumps(patch, default=str), now),
            )
        return self.get_coding_task(task_id)

    def coding_task_events(self, task_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT event,detail_json,created_at FROM coding_task_events "
                "WHERE task_id=? ORDER BY id",
                (task_id,),
            ).fetchall()
        return [
            {
                "event": row["event"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def close(self) -> None:
        """Connections are operation-scoped; retained for lifecycle symmetry."""


def default_workspace_store() -> WorkspaceStore:
    configured = os.getenv("SYNAPSE_UI_DB_PATH")
    if configured:
        path = Path(configured)
    else:
        db_path = os.getenv("SYNAPSE_DB_PATH")
        path = (
            Path(db_path).with_name("workspace.sqlite3")
            if db_path
            else Path.home() / ".synapse" / "workspace.sqlite3"
        )
    return WorkspaceStore(path)
