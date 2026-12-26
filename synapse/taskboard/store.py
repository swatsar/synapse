"""SQLite-backed, lease-fenced agent task board (tasker).

Design boundaries:

* the board stores coordination state and provenance only; it never executes a
  task, spawns a process, or grants capabilities;
* every row is scoped by ``(tenant_id, workspace_id, board_id)``;
* claim tokens are stored as SHA-256 hashes and returned only once;
* transitions use explicit BEGIN IMMEDIATE transactions and optimistic
  ``version`` checks;
* expired claims are returned to ``open`` with an audited system event;
* metadata/evidence reject secret-bearing keys and oversized payloads.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from synapse.taskboard.models import (
    BoardTask,
    PROTOCOL_VERSION,
    TaskBoardConflict,
    TaskBoardError,
    TaskBoardNotFound,
    TaskBoardStatus,
    TaskMessage,
    TaskScope,
    can_transition,
)

_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_BOARD_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_METADATA_BYTES = 32 * 1024
_MAX_EVIDENCE_BYTES = 64 * 1024
_SOURCE_KINDS = frozenset({"operator", "agent", "external", "scheduler", "system"})
_SENDER_KINDS = _SOURCE_KINDS
_MESSAGE_TYPES = frozenset({"comment", "question", "answer", "progress", "handoff", "system"})
_SECRET_KEY_PARTS = (
    "secret",
    "token",
    "password",
    "passwd",
    "credential",
    "api_key",
    "apikey",
    "authorization",
    "private_key",
)
_EXPIRED = object()


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TaskBoardStore:
    """Durable task-board store with leases, dependencies, messages and events."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self._clock = clock or _utc_now
        self._db: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Connection / schema
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def _now_iso(self) -> str:
        return self._now().isoformat()

    def _connect(self) -> sqlite3.Connection:
        if self._db is None:
            if self.db_path != ":memory:":
                Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA busy_timeout=30000")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS taskboard_tasks(
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    board_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    acceptance_criteria_json TEXT NOT NULL,
                    required_capabilities_json TEXT NOT NULL,
                    depends_on_json TEXT NOT NULL,
                    parent_task_id TEXT,
                    priority INTEGER NOT NULL,
                    source_kind TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    correlation_id TEXT,
                    external_ref TEXT,
                    created_by_kind TEXT NOT NULL,
                    created_by_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    claimed_by TEXT,
                    lease_token_hash TEXT,
                    lease_expires_at TEXT,
                    version INTEGER NOT NULL,
                    result_summary TEXT,
                    result_evidence_json TEXT,
                    accepted_by TEXT,
                    accepted_at TEXT,
                    acceptance_note TEXT,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, workspace_id, board_id, task_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_taskboard_external_ref
                    ON taskboard_tasks(tenant_id, workspace_id, board_id, external_ref)
                    WHERE external_ref IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_taskboard_tasks_status
                    ON taskboard_tasks(
                        tenant_id, workspace_id, board_id, status, priority DESC, created_at
                    );
                CREATE TABLE IF NOT EXISTS taskboard_messages(
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    board_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    sender_kind TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    message_type TEXT NOT NULL,
                    body TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, workspace_id, board_id, task_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_taskboard_messages_task
                    ON taskboard_messages(
                        tenant_id, workspace_id, board_id, task_id, created_at
                    );
                CREATE TABLE IF NOT EXISTS taskboard_events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    board_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor_kind TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_taskboard_events_task
                    ON taskboard_events(
                        tenant_id, workspace_id, board_id, task_id, event_id
                    );
                """)
            self._db.commit()
        return self._db

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------
    def _scope(self, scope: TaskScope) -> tuple[str, str, str]:
        if not isinstance(scope, TaskScope):
            raise TaskBoardError("scope is required")
        tenant_id = self._clean(scope.tenant_id, "tenant_id", 128, required=True)
        workspace_id = self._clean(scope.workspace_id, "workspace_id", 1024, required=True)
        board_id = self._clean(scope.board_id or "default", "board_id", 64, required=True)
        if not _BOARD_RE.fullmatch(board_id):
            raise TaskBoardError("invalid board_id")
        return tenant_id, workspace_id, board_id

    @staticmethod
    def _clean(
        value: Any,
        field: str,
        max_len: int,
        *,
        required: bool = False,
    ) -> str:
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise TaskBoardError(f"{field} must be a string")
        text = value.strip()
        if required and not text:
            raise TaskBoardError(f"{field} is required")
        if len(text) > max_len:
            raise TaskBoardError(f"{field} exceeds {max_len} characters")
        if "\x00" in text:
            raise TaskBoardError(f"{field} contains a null byte")
        return text

    @staticmethod
    def _optional_id(value: Any, field: str, max_len: int = 128) -> str | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        text = TaskBoardStore._clean(value, field, max_len, required=True)
        if not _ID_RE.fullmatch(text):
            raise TaskBoardError(f"invalid {field}")
        return text

    def _string_list(self, value: Any, field: str, *, max_items: int = 32) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, (list, tuple)):
            raise TaskBoardError(f"{field} must be a list of strings")
        if len(value) > max_items:
            raise TaskBoardError(f"{field} has too many items")
        result: list[str] = []
        for item in value:
            text = self._clean(item, field, 256, required=True)
            if text not in result:
                result.append(text)
        return result

    def _secret_key(self, value: Any) -> str | None:
        if isinstance(value, dict):
            for key, item in value.items():
                normalized = str(key).lower().replace("-", "_")
                if any(part in normalized for part in _SECRET_KEY_PARTS):
                    return str(key)
                found = self._secret_key(item)
                if found:
                    return found
        elif isinstance(value, (list, tuple)):
            for item in value:
                found = self._secret_key(item)
                if found:
                    return found
        return None

    def _json_object(self, value: Any, field: str, *, max_bytes: int) -> dict[str, Any]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise TaskBoardError(f"{field} must be an object")
        secret = self._secret_key(value)
        if secret:
            raise TaskBoardError(f"{field} contains secret-bearing key: {secret}")
        try:
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise TaskBoardError(f"{field} is not JSON-serializable") from exc
        if len(encoded.encode("utf-8")) > max_bytes:
            raise TaskBoardError(f"{field} exceeds {max_bytes} bytes")
        return json.loads(encoded)

    @staticmethod
    def _row_task(row: sqlite3.Row) -> BoardTask:
        return BoardTask(
            task_id=row["task_id"],
            tenant_id=row["tenant_id"],
            workspace_id=row["workspace_id"],
            board_id=row["board_id"],
            title=row["title"],
            description=row["description"],
            acceptance_criteria=tuple(json.loads(row["acceptance_criteria_json"])),
            required_capabilities=tuple(json.loads(row["required_capabilities_json"])),
            depends_on=tuple(json.loads(row["depends_on_json"])),
            parent_task_id=row["parent_task_id"],
            priority=int(row["priority"]),
            source_kind=row["source_kind"],
            source_id=row["source_id"],
            correlation_id=row["correlation_id"],
            external_ref=row["external_ref"],
            created_by_kind=row["created_by_kind"],
            created_by_id=row["created_by_id"],
            status=TaskBoardStatus(row["status"]),
            claimed_by=row["claimed_by"],
            lease_expires_at=row["lease_expires_at"],
            version=int(row["version"]),
            result_summary=row["result_summary"],
            result_evidence=(
                json.loads(row["result_evidence_json"])
                if row["result_evidence_json"] is not None
                else None
            ),
            accepted_by=row["accepted_by"],
            accepted_at=row["accepted_at"],
            acceptance_note=row["acceptance_note"],
            metadata=json.loads(row["metadata_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _event(
        self,
        db: sqlite3.Connection,
        scope: tuple[str, str, str],
        task_id: str,
        event_type: str,
        *,
        actor_kind: str,
        actor_id: str,
        data: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> None:
        tenant_id, workspace_id, board_id = scope
        db.execute(
            "INSERT INTO taskboard_events("
            "tenant_id, workspace_id, board_id, task_id, event_type, "
            "actor_kind, actor_id, data_json, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (
                tenant_id,
                workspace_id,
                board_id,
                task_id,
                event_type,
                actor_kind,
                actor_id,
                json.dumps(data or {}, ensure_ascii=False, sort_keys=True),
                created_at or self._now_iso(),
            ),
        )

    def _select_task(
        self, db: sqlite3.Connection, scope: tuple[str, str, str], task_id: str
    ) -> sqlite3.Row | None:
        tenant_id, workspace_id, board_id = scope
        return db.execute(
            "SELECT * FROM taskboard_tasks "
            "WHERE tenant_id=? AND workspace_id=? AND board_id=? AND task_id=?",
            (tenant_id, workspace_id, board_id, task_id),
        ).fetchone()

    def _recover_expired_locked(self, db: sqlite3.Connection, scope: tuple[str, str, str]) -> int:
        tenant_id, workspace_id, board_id = scope
        now = self._now_iso()
        rows = db.execute(
            "SELECT task_id, version FROM taskboard_tasks "
            "WHERE tenant_id=? AND workspace_id=? AND board_id=? "
            "AND status=? AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?",
            (tenant_id, workspace_id, board_id, TaskBoardStatus.CLAIMED.value, now),
        ).fetchall()
        for row in rows:
            cursor = db.execute(
                "UPDATE taskboard_tasks SET status=?, claimed_by=NULL, "
                "lease_token_hash=NULL, lease_expires_at=NULL, version=version+1, "
                "updated_at=? WHERE tenant_id=? AND workspace_id=? AND board_id=? "
                "AND task_id=? AND status=? AND version=?",
                (
                    TaskBoardStatus.OPEN.value,
                    now,
                    tenant_id,
                    workspace_id,
                    board_id,
                    row["task_id"],
                    TaskBoardStatus.CLAIMED.value,
                    row["version"],
                ),
            )
            if cursor.rowcount == 1:
                self._event(
                    db,
                    scope,
                    row["task_id"],
                    "lease_expired",
                    actor_kind="system",
                    actor_id="lease_reaper",
                    created_at=now,
                )
        return len(rows)

    def recover_expired_leases(self, scope: TaskScope) -> int:
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            db.execute("BEGIN IMMEDIATE")
            try:
                count = self._recover_expired_locked(db, values)
                db.commit()
            except Exception:
                db.rollback()
                raise
            return count

    # ------------------------------------------------------------------
    # Task operations
    # ------------------------------------------------------------------
    def post_task(
        self,
        scope: TaskScope,
        *,
        title: str,
        description: str,
        acceptance_criteria: Any = None,
        required_capabilities: Any = None,
        depends_on: Any = None,
        parent_task_id: str | None = None,
        priority: int = 5,
        source_kind: str = "operator",
        source_id: str = "",
        correlation_id: str | None = None,
        external_ref: str | None = None,
        metadata: Any = None,
        created_by_kind: str = "principal",
        created_by_id: str = "",
    ) -> tuple[BoardTask, bool]:
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            clean_title = self._clean(title, "title", 240, required=True)
            clean_description = self._clean(description, "description", 20_000, required=True)
            criteria = self._string_list(acceptance_criteria, "acceptance_criteria")
            capabilities = self._string_list(required_capabilities, "required_capabilities")
            deps = self._string_list(depends_on, "depends_on")
            if (
                not isinstance(priority, int)
                or isinstance(priority, bool)
                or not 0 <= priority <= 100
            ):
                raise TaskBoardError("priority must be an integer between 0 and 100")
            source_kind = self._clean(source_kind or "operator", "source_kind", 32, required=True)
            if source_kind not in _SOURCE_KINDS:
                raise TaskBoardError(f"unsupported source_kind: {source_kind}")
            sender_kind = self._clean(
                created_by_kind or "principal", "created_by_kind", 32, required=True
            )
            sender_id = self._clean(
                created_by_id or source_id or "operator", "created_by_id", 128, required=True
            )
            clean_source_id = self._clean(source_id or sender_id, "source_id", 128, required=True)
            parent = self._optional_id(parent_task_id, "parent_task_id")
            corr = self._optional_id(correlation_id, "correlation_id")
            ext_ref = self._optional_id(external_ref, "external_ref")
            meta = self._json_object(metadata, "metadata", max_bytes=_MAX_METADATA_BYTES)
            task_id = f"tb_{uuid.uuid4().hex}"
            if task_id in deps or (parent is not None and parent == task_id):
                raise TaskBoardError("task cannot depend on itself")
            now = self._now_iso()
            db.execute("BEGIN IMMEDIATE")
            try:
                tenant_id, workspace_id, board_id = values
                if ext_ref is not None:
                    existing = db.execute(
                        "SELECT * FROM taskboard_tasks WHERE tenant_id=? AND "
                        "workspace_id=? AND board_id=? AND external_ref=?",
                        (tenant_id, workspace_id, board_id, ext_ref),
                    ).fetchone()
                    if existing is not None:
                        db.rollback()
                        return self._row_task(existing), False
                if parent is not None:
                    if self._select_task(db, values, parent) is None:
                        raise TaskBoardError("parent_task_id does not exist")
                for dependency in deps:
                    if self._select_task(db, values, dependency) is None:
                        raise TaskBoardError(f"dependency does not exist: {dependency}")
                db.execute(
                    "INSERT INTO taskboard_tasks("
                    "tenant_id, workspace_id, board_id, task_id, title, description, "
                    "acceptance_criteria_json, required_capabilities_json, depends_on_json, "
                    "parent_task_id, priority, source_kind, source_id, correlation_id, "
                    "external_ref, created_by_kind, created_by_id, status, claimed_by, "
                    "lease_token_hash, lease_expires_at, version, result_summary, "
                    "result_evidence_json, accepted_by, accepted_at, acceptance_note, "
                    "metadata_json, created_at, updated_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        tenant_id,
                        workspace_id,
                        board_id,
                        task_id,
                        clean_title,
                        clean_description,
                        json.dumps(criteria, ensure_ascii=False),
                        json.dumps(capabilities, ensure_ascii=False),
                        json.dumps(deps, ensure_ascii=False),
                        parent,
                        priority,
                        source_kind,
                        clean_source_id,
                        corr,
                        ext_ref,
                        sender_kind,
                        sender_id,
                        TaskBoardStatus.OPEN.value,
                        None,
                        None,
                        None,
                        1,
                        None,
                        None,
                        None,
                        None,
                        None,
                        json.dumps(meta, ensure_ascii=False, sort_keys=True),
                        now,
                        now,
                    ),
                )
                self._event(
                    db,
                    values,
                    task_id,
                    "task_posted",
                    actor_kind=sender_kind,
                    actor_id=sender_id,
                    data={
                        "source_kind": source_kind,
                        "source_id": clean_source_id,
                        "external_ref": ext_ref,
                        "parent_task_id": parent,
                    },
                    created_at=now,
                )
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            row = self._select_task(db, values, task_id)
            assert row is not None
            return self._row_task(row), True

    def get_task(self, scope: TaskScope, task_id: str) -> BoardTask | None:
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            clean_id = self._clean(task_id, "task_id", 128, required=True)
            db.execute("BEGIN IMMEDIATE")
            try:
                self._recover_expired_locked(db, values)
                db.commit()
            except Exception:
                db.rollback()
                raise
            row = self._select_task(db, values, clean_id)
            return self._row_task(row) if row is not None else None

    def list_tasks(
        self,
        scope: TaskScope,
        *,
        status: TaskBoardStatus | str | None = None,
        claimed_by: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[BoardTask], int]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise TaskBoardError("limit must be between 1 and 200")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise TaskBoardError("offset must be a non-negative integer")
        status_value: str | None = None
        if status is not None:
            try:
                status_value = (
                    status.value
                    if isinstance(status, TaskBoardStatus)
                    else TaskBoardStatus(status).value
                )
            except ValueError as exc:
                raise TaskBoardError(f"unsupported status: {status}") from exc
        claimed = self._clean(claimed_by, "claimed_by", 128, required=False) or None
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            db.execute("BEGIN IMMEDIATE")
            try:
                self._recover_expired_locked(db, values)
                db.commit()
            except Exception:
                db.rollback()
                raise
            clauses = ["tenant_id=?", "workspace_id=?", "board_id=?"]
            args: list[Any] = [tenant_id, workspace_id, board_id]
            if status_value is not None:
                clauses.append("status=?")
                args.append(status_value)
            if claimed is not None:
                clauses.append("claimed_by=?")
                args.append(claimed)
            where = " AND ".join(clauses)
            total = int(
                db.execute(
                    # Only fixed predicates are joined. All values are bound.
                    f"SELECT COUNT(*) FROM taskboard_tasks WHERE {where}",  # nosec B608
                    args,
                ).fetchone()[0]
            )
            rows = db.execute(
                # Only fixed predicates are joined. All values are bound.
                f"SELECT * FROM taskboard_tasks WHERE {where} "  # nosec B608
                "ORDER BY priority DESC, created_at ASC, task_id ASC LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
            return [self._row_task(row) for row in rows], total

    def _claimed_row(
        self,
        db: sqlite3.Connection,
        scope: tuple[str, str, str],
        task_id: str,
        *,
        agent_id: str,
        lease_token: str,
    ) -> sqlite3.Row:
        row = self._select_task(db, scope, task_id)
        if row is None:
            raise TaskBoardNotFound("task not found")
        if row["status"] != TaskBoardStatus.CLAIMED.value:
            raise TaskBoardConflict(f"task is {row['status']}, not claimed")
        token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
        stored = row["lease_token_hash"] or ""
        if row["claimed_by"] != agent_id or not hmac.compare_digest(stored, token_hash):
            raise TaskBoardConflict("lease owner or token does not match")
        return row

    def claim_task(
        self,
        scope: TaskScope,
        task_id: str,
        *,
        agent_id: str,
        lease_seconds: int = 300,
        expected_version: int | None = None,
        actor_kind: str = "agent",
    ) -> tuple[BoardTask, str]:
        if (
            not isinstance(lease_seconds, int)
            or isinstance(lease_seconds, bool)
            or not 5 <= lease_seconds <= 3600
        ):
            raise TaskBoardError("lease_seconds must be between 5 and 3600")
        clean_agent = self._clean(agent_id, "agent_id", 128, required=True)
        if not _ID_RE.fullmatch(clean_agent):
            raise TaskBoardError("invalid agent_id")
        clean_task = self._clean(task_id, "task_id", 128, required=True)
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            lease_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(lease_token.encode("utf-8")).hexdigest()
            now_dt = self._now()
            now = now_dt.isoformat()
            expires = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
            db.execute("BEGIN IMMEDIATE")
            try:
                self._recover_expired_locked(db, values)
                row = self._select_task(db, values, clean_task)
                if row is None:
                    raise TaskBoardNotFound("task not found")
                if expected_version is not None and int(row["version"]) != expected_version:
                    raise TaskBoardConflict("stale task version")
                current = TaskBoardStatus(row["status"])
                if current is not TaskBoardStatus.OPEN or not can_transition(
                    current, TaskBoardStatus.CLAIMED
                ):
                    raise TaskBoardConflict(f"task is {current.value}, not open")
                dependency_ids = json.loads(row["depends_on_json"])
                for dependency in dependency_ids:
                    dep_row = self._select_task(db, values, dependency)
                    if dep_row is None or dep_row["status"] != TaskBoardStatus.COMPLETED.value:
                        raise TaskBoardConflict(f"dependencies_not_completed: {dependency}")
                cursor = db.execute(
                    "UPDATE taskboard_tasks SET status=?, claimed_by=?, "
                    "lease_token_hash=?, lease_expires_at=?, version=version+1, "
                    "updated_at=? WHERE tenant_id=? AND workspace_id=? AND board_id=? "
                    "AND task_id=? AND status=? AND version=?",
                    (
                        TaskBoardStatus.CLAIMED.value,
                        clean_agent,
                        token_hash,
                        expires,
                        now,
                        tenant_id,
                        workspace_id,
                        board_id,
                        clean_task,
                        TaskBoardStatus.OPEN.value,
                        row["version"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise TaskBoardConflict("task was claimed concurrently")
                self._event(
                    db,
                    values,
                    clean_task,
                    "claimed",
                    actor_kind=actor_kind if actor_kind in _SENDER_KINDS else "agent",
                    actor_id=clean_agent,
                    data={"lease_expires_at": expires},
                    created_at=now,
                )
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            updated = self._select_task(db, values, clean_task)
            assert updated is not None
            return self._row_task(updated), lease_token

    def heartbeat(
        self,
        scope: TaskScope,
        task_id: str,
        *,
        agent_id: str,
        lease_token: str,
        lease_seconds: int = 300,
    ) -> BoardTask:
        if (
            not isinstance(lease_seconds, int)
            or isinstance(lease_seconds, bool)
            or not 5 <= lease_seconds <= 3600
        ):
            raise TaskBoardError("lease_seconds must be between 5 and 3600")
        clean_agent = self._clean(agent_id, "agent_id", 128, required=True)
        token = self._clean(lease_token, "lease_token", 256, required=True)
        clean_task = self._clean(task_id, "task_id", 128, required=True)
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            now_dt = self._now()
            now = now_dt.isoformat()
            expires = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
            db.execute("BEGIN IMMEDIATE")
            try:
                self._recover_expired_locked(db, values)
                row = self._claimed_row(
                    db, values, clean_task, agent_id=clean_agent, lease_token=token
                )
                cursor = db.execute(
                    "UPDATE taskboard_tasks SET lease_expires_at=?, "
                    "version=version+1, updated_at=? WHERE tenant_id=? AND "
                    "workspace_id=? AND board_id=? AND task_id=? AND status=? "
                    "AND version=?",
                    (
                        expires,
                        now,
                        tenant_id,
                        workspace_id,
                        board_id,
                        clean_task,
                        TaskBoardStatus.CLAIMED.value,
                        row["version"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise TaskBoardConflict("lease heartbeat lost race")
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            updated = self._select_task(db, values, clean_task)
            assert updated is not None
            return self._row_task(updated)

    def release_task(
        self,
        scope: TaskScope,
        task_id: str,
        *,
        agent_id: str,
        lease_token: str,
        reason: str | None = None,
    ) -> BoardTask:
        clean_agent = self._clean(agent_id, "agent_id", 128, required=True)
        token = self._clean(lease_token, "lease_token", 256, required=True)
        clean_task = self._clean(task_id, "task_id", 128, required=True)
        clean_reason = self._clean(reason, "reason", 2000, required=False) or None
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            now = self._now_iso()
            db.execute("BEGIN IMMEDIATE")
            try:
                self._recover_expired_locked(db, values)
                row = self._claimed_row(
                    db, values, clean_task, agent_id=clean_agent, lease_token=token
                )
                cursor = db.execute(
                    "UPDATE taskboard_tasks SET status=?, claimed_by=NULL, "
                    "lease_token_hash=NULL, lease_expires_at=NULL, version=version+1, "
                    "updated_at=? WHERE tenant_id=? AND workspace_id=? AND board_id=? "
                    "AND task_id=? AND status=? AND version=?",
                    (
                        TaskBoardStatus.OPEN.value,
                        now,
                        tenant_id,
                        workspace_id,
                        board_id,
                        clean_task,
                        TaskBoardStatus.CLAIMED.value,
                        row["version"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise TaskBoardConflict("lease release lost race")
                self._event(
                    db,
                    values,
                    clean_task,
                    "released",
                    actor_kind="agent",
                    actor_id=clean_agent,
                    data={"reason": clean_reason},
                    created_at=now,
                )
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            updated = self._select_task(db, values, clean_task)
            assert updated is not None
            return self._row_task(updated)

    def submit_task(
        self,
        scope: TaskScope,
        task_id: str,
        *,
        agent_id: str,
        lease_token: str,
        result_summary: str,
        evidence: Any = None,
    ) -> BoardTask:
        clean_agent = self._clean(agent_id, "agent_id", 128, required=True)
        token = self._clean(lease_token, "lease_token", 256, required=True)
        clean_task = self._clean(task_id, "task_id", 128, required=True)
        summary = self._clean(result_summary, "result_summary", 20_000, required=True)
        clean_evidence = self._json_object(evidence, "evidence", max_bytes=_MAX_EVIDENCE_BYTES)
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            now = self._now_iso()
            db.execute("BEGIN IMMEDIATE")
            try:
                self._recover_expired_locked(db, values)
                row = self._claimed_row(
                    db, values, clean_task, agent_id=clean_agent, lease_token=token
                )
                cursor = db.execute(
                    "UPDATE taskboard_tasks SET status=?, result_summary=?, "
                    "result_evidence_json=?, lease_token_hash=NULL, "
                    "lease_expires_at=NULL, version=version+1, updated_at=? "
                    "WHERE tenant_id=? AND workspace_id=? AND board_id=? "
                    "AND task_id=? AND status=? AND version=?",
                    (
                        TaskBoardStatus.SUBMITTED.value,
                        summary,
                        json.dumps(clean_evidence, ensure_ascii=False, sort_keys=True),
                        now,
                        tenant_id,
                        workspace_id,
                        board_id,
                        clean_task,
                        TaskBoardStatus.CLAIMED.value,
                        row["version"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise TaskBoardConflict("submission lost race")
                self._event(
                    db,
                    values,
                    clean_task,
                    "submitted",
                    actor_kind="agent",
                    actor_id=clean_agent,
                    data={"summary_length": len(summary)},
                    created_at=now,
                )
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            updated = self._select_task(db, values, clean_task)
            assert updated is not None
            return self._row_task(updated)

    def accept_task(
        self,
        scope: TaskScope,
        task_id: str,
        *,
        accepted_by: str,
        note: str | None = None,
        expected_version: int | None = None,
    ) -> BoardTask:
        clean_task = self._clean(task_id, "task_id", 128, required=True)
        actor = self._clean(accepted_by, "accepted_by", 128, required=True)
        clean_note = self._clean(note, "note", 2000, required=False) or None
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            now = self._now_iso()
            db.execute("BEGIN IMMEDIATE")
            try:
                self._recover_expired_locked(db, values)
                row = self._select_task(db, values, clean_task)
                if row is None:
                    raise TaskBoardNotFound("task not found")
                if row["status"] != TaskBoardStatus.SUBMITTED.value:
                    raise TaskBoardConflict(f"task is {row['status']}, not submitted")
                if expected_version is not None and int(row["version"]) != expected_version:
                    raise TaskBoardConflict("stale task version")
                cursor = db.execute(
                    "UPDATE taskboard_tasks SET status=?, accepted_by=?, "
                    "accepted_at=?, acceptance_note=?, version=version+1, updated_at=? "
                    "WHERE tenant_id=? AND workspace_id=? AND board_id=? AND task_id=? "
                    "AND status=? AND version=?",
                    (
                        TaskBoardStatus.COMPLETED.value,
                        actor,
                        now,
                        clean_note,
                        now,
                        tenant_id,
                        workspace_id,
                        board_id,
                        clean_task,
                        TaskBoardStatus.SUBMITTED.value,
                        row["version"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise TaskBoardConflict("accept lost race")
                self._event(
                    db,
                    values,
                    clean_task,
                    "accepted",
                    actor_kind="operator",
                    actor_id=actor,
                    data={"note": clean_note},
                    created_at=now,
                )
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            updated = self._select_task(db, values, clean_task)
            assert updated is not None
            return self._row_task(updated)

    def reject_task(
        self,
        scope: TaskScope,
        task_id: str,
        *,
        rejected_by: str,
        reason: str,
        expected_version: int | None = None,
    ) -> BoardTask:
        clean_task = self._clean(task_id, "task_id", 128, required=True)
        actor = self._clean(rejected_by, "rejected_by", 128, required=True)
        clean_reason = self._clean(reason, "reason", 2000, required=True)
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            now = self._now_iso()
            db.execute("BEGIN IMMEDIATE")
            try:
                self._recover_expired_locked(db, values)
                row = self._select_task(db, values, clean_task)
                if row is None:
                    raise TaskBoardNotFound("task not found")
                if row["status"] != TaskBoardStatus.SUBMITTED.value:
                    raise TaskBoardConflict(f"task is {row['status']}, not submitted")
                if expected_version is not None and int(row["version"]) != expected_version:
                    raise TaskBoardConflict("stale task version")
                cursor = db.execute(
                    "UPDATE taskboard_tasks SET status=?, claimed_by=NULL, "
                    "lease_token_hash=NULL, lease_expires_at=NULL, result_summary=NULL, "
                    "result_evidence_json=NULL, version=version+1, updated_at=? "
                    "WHERE tenant_id=? AND workspace_id=? AND board_id=? AND task_id=? "
                    "AND status=? AND version=?",
                    (
                        TaskBoardStatus.OPEN.value,
                        now,
                        tenant_id,
                        workspace_id,
                        board_id,
                        clean_task,
                        TaskBoardStatus.SUBMITTED.value,
                        row["version"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise TaskBoardConflict("reject lost race")
                self._event(
                    db,
                    values,
                    clean_task,
                    "rejected",
                    actor_kind="operator",
                    actor_id=actor,
                    data={"reason": clean_reason},
                    created_at=now,
                )
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            updated = self._select_task(db, values, clean_task)
            assert updated is not None
            return self._row_task(updated)

    def cancel_task(
        self,
        scope: TaskScope,
        task_id: str,
        *,
        cancelled_by: str,
        reason: str | None = None,
        expected_version: int | None = None,
    ) -> BoardTask:
        clean_task = self._clean(task_id, "task_id", 128, required=True)
        actor = self._clean(cancelled_by, "cancelled_by", 128, required=True)
        clean_reason = self._clean(reason, "reason", 2000, required=False) or None
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            now = self._now_iso()
            db.execute("BEGIN IMMEDIATE")
            try:
                self._recover_expired_locked(db, values)
                row = self._select_task(db, values, clean_task)
                if row is None:
                    raise TaskBoardNotFound("task not found")
                current = TaskBoardStatus(row["status"])
                if current in {TaskBoardStatus.COMPLETED, TaskBoardStatus.CANCELLED}:
                    raise TaskBoardConflict(f"task is already {current.value}")
                if expected_version is not None and int(row["version"]) != expected_version:
                    raise TaskBoardConflict("stale task version")
                cursor = db.execute(
                    "UPDATE taskboard_tasks SET status=?, claimed_by=NULL, "
                    "lease_token_hash=NULL, lease_expires_at=NULL, version=version+1, "
                    "updated_at=? WHERE tenant_id=? AND workspace_id=? AND board_id=? "
                    "AND task_id=? AND status=? AND version=?",
                    (
                        TaskBoardStatus.CANCELLED.value,
                        now,
                        tenant_id,
                        workspace_id,
                        board_id,
                        clean_task,
                        current.value,
                        row["version"],
                    ),
                )
                if cursor.rowcount != 1:
                    raise TaskBoardConflict("cancel lost race")
                self._event(
                    db,
                    values,
                    clean_task,
                    "cancelled",
                    actor_kind="operator",
                    actor_id=actor,
                    data={"reason": clean_reason},
                    created_at=now,
                )
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            updated = self._select_task(db, values, clean_task)
            assert updated is not None
            return self._row_task(updated)

    # ------------------------------------------------------------------
    # Messages and events
    # ------------------------------------------------------------------
    def add_message(
        self,
        scope: TaskScope,
        task_id: str,
        *,
        body: str,
        sender_kind: str = "operator",
        sender_id: str = "",
        message_type: str = "comment",
        metadata: Any = None,
    ) -> TaskMessage:
        clean_task = self._clean(task_id, "task_id", 128, required=True)
        clean_body = self._clean(body, "body", 20_000, required=True)
        clean_kind = self._clean(sender_kind or "operator", "sender_kind", 32, required=True)
        if clean_kind not in _SENDER_KINDS:
            raise TaskBoardError(f"unsupported sender_kind: {clean_kind}")
        clean_sender = self._clean(sender_id or "operator", "sender_id", 128, required=True)
        clean_type = self._clean(message_type or "comment", "message_type", 32, required=True)
        if clean_type not in _MESSAGE_TYPES:
            raise TaskBoardError(f"unsupported message_type: {clean_type}")
        meta = self._json_object(metadata, "metadata", max_bytes=_MAX_METADATA_BYTES)
        message_id = f"msg_{uuid.uuid4().hex}"
        now = self._now_iso()
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._select_task(db, values, clean_task)
                if row is None:
                    raise TaskBoardNotFound("task not found")
                db.execute(
                    "INSERT INTO taskboard_messages("
                    "tenant_id, workspace_id, board_id, task_id, message_id, "
                    "sender_kind, sender_id, message_type, body, metadata_json, created_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        tenant_id,
                        workspace_id,
                        board_id,
                        clean_task,
                        message_id,
                        clean_kind,
                        clean_sender,
                        clean_type,
                        clean_body,
                        json.dumps(meta, ensure_ascii=False, sort_keys=True),
                        now,
                    ),
                )
                self._event(
                    db,
                    values,
                    clean_task,
                    "message_added",
                    actor_kind=clean_kind,
                    actor_id=clean_sender,
                    data={"message_id": message_id, "message_type": clean_type},
                    created_at=now,
                )
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            return TaskMessage(
                message_id=message_id,
                task_id=clean_task,
                sender_kind=clean_kind,
                sender_id=clean_sender,
                message_type=clean_type,
                body=clean_body,
                metadata=meta,
                created_at=now,
            )

    def list_messages(
        self,
        scope: TaskScope,
        task_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[TaskMessage]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise TaskBoardError("limit must be between 1 and 500")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise TaskBoardError("offset must be a non-negative integer")
        clean_task = self._clean(task_id, "task_id", 128, required=True)
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            if self._select_task(db, values, clean_task) is None:
                raise TaskBoardNotFound("task not found")
            rows = db.execute(
                "SELECT * FROM taskboard_messages WHERE tenant_id=? AND "
                "workspace_id=? AND board_id=? AND task_id=? "
                "ORDER BY created_at ASC, message_id ASC LIMIT ? OFFSET ?",
                (tenant_id, workspace_id, board_id, clean_task, limit, offset),
            ).fetchall()
            return [
                TaskMessage(
                    message_id=row["message_id"],
                    task_id=row["task_id"],
                    sender_kind=row["sender_kind"],
                    sender_id=row["sender_id"],
                    message_type=row["message_type"],
                    body=row["body"],
                    metadata=json.loads(row["metadata_json"]),
                    created_at=row["created_at"],
                )
                for row in rows
            ]

    def list_events(
        self,
        scope: TaskScope,
        task_id: str,
        *,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise TaskBoardError("limit must be between 1 and 1000")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise TaskBoardError("offset must be a non-negative integer")
        clean_task = self._clean(task_id, "task_id", 128, required=True)
        with self._lock:
            db = self._connect()
            values = self._scope(scope)
            tenant_id, workspace_id, board_id = values
            if self._select_task(db, values, clean_task) is None:
                raise TaskBoardNotFound("task not found")
            rows = db.execute(
                "SELECT event_id, event_type, actor_kind, actor_id, data_json, "
                "created_at FROM taskboard_events WHERE tenant_id=? AND "
                "workspace_id=? AND board_id=? AND task_id=? "
                "ORDER BY event_id ASC LIMIT ? OFFSET ?",
                (tenant_id, workspace_id, board_id, clean_task, limit, offset),
            ).fetchall()
            return [
                {
                    "event_id": int(row["event_id"]),
                    "task_id": clean_task,
                    "event_type": row["event_type"],
                    "actor_kind": row["actor_kind"],
                    "actor_id": row["actor_id"],
                    "data": json.loads(row["data_json"]),
                    "created_at": row["created_at"],
                    "protocol_version": PROTOCOL_VERSION,
                }
                for row in rows
            ]


__all__ = ["TaskBoardStore", "PROTOCOL_VERSION"]
