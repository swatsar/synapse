"""SQLite-backed durable long-horizon coding/computer task coordinator.

Stores scoped plans, step descriptors for existing gated actions, recorded
results/receipts, retries, budgets, pause/resume, checkpoints and events. It
never executes a step, never approves an action and never grants capabilities.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from synapse.cognition.models import (
    CognitionScope,
    CognitionValidationError,
)
from synapse.cognition.validation import (
    canonical_json,
    clean_text,
    sha256_text,
    validate_json_mapping,
)
from synapse.horizon.models import (
    HorizonConflict,
    HorizonNotFound,
    HorizonSession,
    HorizonStep,
    PROTOCOL_VERSION,
    SessionStatus,
    StepStatus,
    TERMINAL_SESSION_STATUSES,
)
from synapse.horizon.planner import normalize_step

_MAX_TITLE_CHARS = 240
_MAX_OBJECTIVE_CHARS = 20_000
_MAX_STEPS = 64
_MAX_STEP_BUDGET = 128
_MAX_ATTEMPTS = 10
_MAX_ACCEPTANCE = 16
_MAX_METADATA_BYTES = 32 * 1024
_MAX_RESULT_BYTES = 32 * 1024
_MAX_RECEIPT_BYTES = 8 * 1024
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_STEP_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_RECORD_STATUSES = frozenset({"completed", "failed", "blocked", "skipped"})


def _utc_now() -> datetime:
    return datetime.now(UTC)


class HorizonStore:
    """Durable coordination store for long-running coding/computer plans."""

    protocol_version: str = PROTOCOL_VERSION

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._db: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    def _now_iso(self) -> str:
        return _utc_now().isoformat()

    def _connect(self) -> sqlite3.Connection:
        if self._db is None:
            if self.db_path != ":memory:":
                Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA busy_timeout=30000")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS horizon_sessions(
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    acceptance_criteria_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    max_steps INTEGER NOT NULL,
                    max_attempts INTEGER NOT NULL,
                    steps_used INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    created_by_kind TEXT NOT NULL,
                    created_by_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, workspace_id, user_id, session_id)
                );
                CREATE INDEX IF NOT EXISTS idx_horizon_sessions_scope
                    ON horizon_sessions(
                        tenant_id, workspace_id, user_id, status, updated_at DESC
                    );
                CREATE TABLE IF NOT EXISTS horizon_steps(
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    action_name TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    required_capabilities_json TEXT NOT NULL,
                    risk_level INTEGER NOT NULL,
                    requires_approval INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT,
                    PRIMARY KEY (
                        tenant_id, workspace_id, user_id, session_id, step_id
                    )
                );
                CREATE INDEX IF NOT EXISTS idx_horizon_steps_session
                    ON horizon_steps(
                        tenant_id, workspace_id, user_id, session_id, position
                    );
                CREATE TABLE IF NOT EXISTS horizon_events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    step_id TEXT,
                    event_type TEXT NOT NULL,
                    actor_kind TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_horizon_events_session
                    ON horizon_events(
                        tenant_id, workspace_id, user_id, session_id, event_id
                    );
                CREATE TABLE IF NOT EXISTS horizon_checkpoints(
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    checkpoint_id TEXT NOT NULL,
                    note TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    created_by_kind TEXT NOT NULL,
                    created_by_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (
                        tenant_id, workspace_id, user_id, session_id, checkpoint_id
                    )
                );
                CREATE INDEX IF NOT EXISTS idx_horizon_checkpoints_session
                    ON horizon_checkpoints(
                        tenant_id, workspace_id, user_id, session_id, created_at DESC
                    );
                """)
            self._db.commit()
        return self._db

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    @staticmethod
    def _clean(value: Any, field: str, max_len: int, *, required: bool = False) -> str:
        return clean_text(value, field, max_len, required=required)

    def _scope(self, scope: CognitionScope) -> tuple[str, str, str]:
        if not isinstance(scope, CognitionScope):
            raise CognitionValidationError("scope is required")
        return (
            self._clean(scope.tenant_id, "tenant_id", 128, required=True),
            self._clean(scope.workspace_id, "workspace_id", 1024, required=True),
            self._clean(scope.user_id, "user_id", 256, required=True),
        )

    @staticmethod
    def _event(
        db: sqlite3.Connection,
        scope: tuple[str, str, str],
        session_id: str,
        step_id: str | None,
        event_type: str,
        actor_kind: str,
        actor_id: str,
        data: Mapping[str, Any],
        created_at: str,
    ) -> None:
        db.execute(
            "INSERT INTO horizon_events("
            "tenant_id, workspace_id, user_id, session_id, step_id, event_type, "
            "actor_kind, actor_id, data_json, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                *scope,
                session_id,
                step_id,
                event_type,
                actor_kind,
                actor_id,
                canonical_json(dict(data)),
                created_at,
            ),
        )

    @staticmethod
    def _row_session(row: sqlite3.Row) -> HorizonSession:
        return HorizonSession(
            session_id=row["session_id"],
            tenant_id=row["tenant_id"],
            workspace_id=row["workspace_id"],
            user_id=row["user_id"],
            title=row["title"],
            objective=row["objective"],
            acceptance_criteria=tuple(json.loads(row["acceptance_criteria_json"] or "[]")),
            status=SessionStatus(row["status"]),
            max_steps=int(row["max_steps"]),
            max_attempts=int(row["max_attempts"]),
            steps_used=int(row["steps_used"]),
            metadata=dict(json.loads(row["metadata_json"] or "{}")),
            version=int(row["version"]),
            created_by_kind=row["created_by_kind"],
            created_by_id=row["created_by_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_step(row: sqlite3.Row) -> HorizonStep:
        result = dict(json.loads(row["result_json"])) if row["result_json"] else None
        return HorizonStep(
            session_id=row["session_id"],
            step_id=row["step_id"],
            position=int(row["position"]),
            title=row["title"],
            action_type=row["action_type"],
            action_name=row["action_name"],
            params=dict(json.loads(row["params_json"] or "{}")),
            required_capabilities=tuple(json.loads(row["required_capabilities_json"] or "[]")),
            risk_level=int(row["risk_level"]),
            requires_approval=bool(row["requires_approval"]),
            status=StepStatus(row["status"]),
            attempts=int(row["attempts"]),
            result=result,
            error=row["error"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
        )

    def _fetch_session(
        self, db: sqlite3.Connection, scope: tuple[str, str, str], session_id: str
    ) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM horizon_sessions WHERE tenant_id=? AND "
            "workspace_id=? AND user_id=? AND session_id=?",
            (*scope, session_id),
        ).fetchone()

    def _fetch_step(
        self,
        db: sqlite3.Connection,
        scope: tuple[str, str, str],
        session_id: str,
        step_id: str,
    ) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM horizon_steps WHERE tenant_id=? AND workspace_id=? "
            "AND user_id=? AND session_id=? AND step_id=?",
            (*scope, session_id, step_id),
        ).fetchone()

    def _steps_locked(
        self, db: sqlite3.Connection, scope: tuple[str, str, str], session_id: str
    ) -> list[HorizonStep]:
        rows = db.execute(
            "SELECT * FROM horizon_steps WHERE tenant_id=? AND workspace_id=? "
            "AND user_id=? AND session_id=? ORDER BY position ASC, step_id ASC",
            (*scope, session_id),
        ).fetchall()
        return [self._row_step(row) for row in rows]

    @staticmethod
    def _progress(session: HorizonSession, steps: Sequence[HorizonStep]) -> dict[str, Any]:
        counts = {status.value: 0 for status in StepStatus}
        for step in steps:
            counts[step.status.value] += 1
        total = len(steps)
        finished = counts["completed"] + counts["skipped"]
        return {
            "total_steps": total,
            "completed_steps": counts["completed"],
            "skipped_steps": counts["skipped"],
            "pending_steps": counts["pending"],
            "failed_steps": counts["failed"],
            "blocked_steps": counts["blocked"],
            "steps_used": session.steps_used,
            "max_steps": session.max_steps,
            "percent_complete": round(100.0 * finished / total, 2) if total else 0.0,
        }

    @staticmethod
    def _next_pending(steps: Sequence[HorizonStep]) -> HorizonStep | None:
        return next((step for step in steps if step.status is StepStatus.PENDING), None)

    def _session_info_locked(
        self,
        db: sqlite3.Connection,
        scope: tuple[str, str, str],
        session_row: sqlite3.Row,
    ) -> dict[str, Any]:
        session = self._row_session(session_row)
        steps = self._steps_locked(db, scope, session.session_id)
        next_step = self._next_pending(steps) if session.status is SessionStatus.ACTIVE else None
        return {
            "session": session.to_dict(),
            "steps": [step.to_dict() for step in steps],
            "progress": self._progress(session, steps),
            "next_step": self._next_descriptor(next_step) if next_step else None,
            "protocol_version": PROTOCOL_VERSION,
        }

    @staticmethod
    def _next_descriptor(step: HorizonStep) -> dict[str, Any]:
        return {
            "step": step.to_dict(),
            "gated_action": {
                "action_type": step.action_type,
                "action_name": step.action_name,
                "params": dict(step.params),
                "required_capabilities": list(step.required_capabilities),
                "risk_level": step.risk_level,
                "requires_approval": step.requires_approval,
            },
            "note": (
                "execute this only through InvocationService (approval-bound "
                "for risk >= threshold), then record the result via horizon record"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }

    def create_session(
        self,
        scope: CognitionScope,
        *,
        title: str,
        objective: str,
        steps: Sequence[Mapping[str, Any]] | None = None,
        acceptance_criteria: Sequence[str] | None = None,
        max_steps: int | None = None,
        max_attempts: int = 3,
        metadata: Mapping[str, Any] | None = None,
        created_by_kind: str = "operator",
        created_by_id: str = "",
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        title_text = self._clean(title, "title", _MAX_TITLE_CHARS, required=True)
        objective_text = self._clean(objective, "objective", _MAX_OBJECTIVE_CHARS, required=True)
        raw_steps = list(steps or [])
        if not raw_steps:
            raise CognitionValidationError("at least one step is required")
        if not 1 <= len(raw_steps) <= _MAX_STEPS:
            raise CognitionValidationError(f"steps must contain between 1 and {_MAX_STEPS} items")
        normalized_steps: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for index, raw in enumerate(raw_steps):
            step = normalize_step(raw, index)
            if step["step_id"] in seen_ids:
                raise CognitionValidationError(f"duplicate step_id: {step['step_id']}")
            seen_ids.add(step["step_id"])
            normalized_steps.append(step)
        if acceptance_criteria is None:
            criteria: tuple[str, ...] = ()
        else:
            if isinstance(acceptance_criteria, (str, bytes)) or not isinstance(
                acceptance_criteria, (list, tuple)
            ):
                raise CognitionValidationError("acceptance_criteria must be a list of strings")
            cleaned = [
                self._clean(item, "acceptance_criteria", 500, required=True)
                for item in acceptance_criteria
            ]
            if len(cleaned) > _MAX_ACCEPTANCE:
                raise CognitionValidationError(
                    f"at most {_MAX_ACCEPTANCE} acceptance criteria are allowed"
                )
            criteria = tuple(cleaned)
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
            raise CognitionValidationError("max_attempts must be an integer")
        if not 1 <= max_attempts <= _MAX_ATTEMPTS:
            raise CognitionValidationError(f"max_attempts must be between 1 and {_MAX_ATTEMPTS}")
        if max_steps is None:
            max_steps_value = min(_MAX_STEP_BUDGET, len(normalized_steps) * max_attempts)
        else:
            if isinstance(max_steps, bool) or not isinstance(max_steps, int):
                raise CognitionValidationError("max_steps must be an integer")
            if not len(normalized_steps) <= max_steps <= _MAX_STEP_BUDGET:
                raise CognitionValidationError(
                    f"max_steps must be between {len(normalized_steps)} and " f"{_MAX_STEP_BUDGET}"
                )
            max_steps_value = max_steps
        metadata_value = validate_json_mapping(
            metadata or {}, field="metadata", max_bytes=_MAX_METADATA_BYTES
        )
        now_iso = self._now_iso()
        session_id = f"hz_{uuid.uuid4().hex[:16]}"
        actor_kind = self._clean(created_by_kind, "created_by_kind", 32, required=True)
        actor_id = self._clean(created_by_id, "created_by_id", 200)
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "INSERT INTO horizon_sessions("
                    "tenant_id, workspace_id, user_id, session_id, title, "
                    "objective, acceptance_criteria_json, status, max_steps, "
                    "max_attempts, steps_used, metadata_json, version, "
                    "created_by_kind, created_by_id, created_at, updated_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        *scope_values,
                        session_id,
                        title_text,
                        objective_text,
                        json.dumps(list(criteria), ensure_ascii=False),
                        SessionStatus.ACTIVE.value,
                        max_steps_value,
                        max_attempts,
                        0,
                        canonical_json(metadata_value),
                        1,
                        actor_kind,
                        actor_id,
                        now_iso,
                        now_iso,
                    ),
                )
                for position, step in enumerate(normalized_steps):
                    db.execute(
                        "INSERT INTO horizon_steps("
                        "tenant_id, workspace_id, user_id, session_id, step_id, "
                        "position, title, action_type, action_name, params_json, "
                        "required_capabilities_json, risk_level, requires_approval, "
                        "status, attempts, result_json, error, created_at, "
                        "started_at, completed_at"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            *scope_values,
                            session_id,
                            step["step_id"],
                            position,
                            step["title"],
                            step["action_type"],
                            step["action_name"],
                            canonical_json(step["params"]),
                            json.dumps(
                                list(step["required_capabilities"]),
                                ensure_ascii=False,
                            ),
                            step["risk_level"],
                            int(step["requires_approval"]),
                            StepStatus.PENDING.value,
                            0,
                            None,
                            None,
                            now_iso,
                            None,
                            None,
                        ),
                    )
                self._event(
                    db,
                    scope_values,
                    session_id,
                    None,
                    "session_created",
                    actor_kind,
                    actor_id,
                    {
                        "steps": len(normalized_steps),
                        "max_steps": max_steps_value,
                        "max_attempts": max_attempts,
                    },
                    now_iso,
                )
                row = self._fetch_session(db, scope_values, session_id)
                db.commit()
                return self._session_info_locked(db, scope_values, row)
            except Exception:
                db.rollback()
                raise

    def get_session(self, scope: CognitionScope, session_id: str) -> dict[str, Any] | None:
        scope_values = self._scope(scope)
        session_text = self._clean(session_id, "session_id", 64, required=True)
        with self._lock:
            db = self._connect()
            row = self._fetch_session(db, scope_values, session_text)
            if row is None:
                return None
            return self._session_info_locked(db, scope_values, row)

    def list_sessions(
        self,
        scope: CognitionScope,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        scope_values = self._scope(scope)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise CognitionValidationError("limit must be between 1 and 200")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise CognitionValidationError("offset must be a non-negative integer")
        clauses = ["tenant_id=?", "workspace_id=?", "user_id=?"]
        params: list[Any] = list(scope_values)
        if status is not None:
            status_value = str(status).strip().lower()
            try:
                SessionStatus(status_value)
            except ValueError as exc:
                raise CognitionValidationError(f"unsupported session status: {status}") from exc
            clauses.append("status=?")
            params.append(status_value)
        where = " AND ".join(clauses)
        with self._lock:
            db = self._connect()
            total = int(
                db.execute(
                    # Only fixed predicates are joined. All values are bound.
                    f"SELECT COUNT(*) FROM horizon_sessions WHERE {where}",  # nosec B608
                    params,
                ).fetchone()[0]
            )
            rows = db.execute(
                # Only fixed predicates are joined. All values are bound.
                f"SELECT * FROM horizon_sessions WHERE {where} "  # nosec B608
                "ORDER BY updated_at DESC, session_id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
            sessions = []
            for row in rows:
                session = self._row_session(row)
                steps = self._steps_locked(db, scope_values, session.session_id)
                next_step = (
                    self._next_pending(steps) if session.status is SessionStatus.ACTIVE else None
                )
                sessions.append(
                    {
                        "session": session.to_dict(),
                        "progress": self._progress(session, steps),
                        "next_step_id": next_step.step_id if next_step else None,
                        "protocol_version": PROTOCOL_VERSION,
                    }
                )
        return sessions, total

    def record_step(
        self,
        scope: CognitionScope,
        session_id: str,
        step_id: str,
        *,
        status: str,
        result: Mapping[str, Any] | None = None,
        error: str | None = None,
        invocation_receipt: Mapping[str, Any] | None = None,
        actor_kind: str = "agent",
        actor_id: str = "",
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        session_text = self._clean(session_id, "session_id", 64, required=True)
        step_text = self._clean(step_id, "step_id", 64, required=True)
        if not _STEP_ID_RE.fullmatch(step_text):
            raise CognitionValidationError("invalid step_id")
        status_value = str(status or "").strip().lower()
        if status_value not in _RECORD_STATUSES:
            raise CognitionValidationError(f"unsupported step status: {status}")
        result_value = validate_json_mapping(
            result or {}, field="result", max_bytes=_MAX_RESULT_BYTES
        )
        receipt_value = validate_json_mapping(
            invocation_receipt or {},
            field="invocation_receipt",
            max_bytes=_MAX_RECEIPT_BYTES,
        )
        error_text = self._clean(error, "error", 2_000)
        if status_value in {"failed", "blocked"} and not error_text:
            error_text = f"step recorded as {status_value}"
        if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 1
        ):
            raise CognitionValidationError("expected_version must be a positive integer")
        now_iso = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                session_row = self._fetch_session(db, scope_values, session_text)
                if session_row is None:
                    raise HorizonNotFound("horizon session not found")
                session = self._row_session(session_row)
                if expected_version is not None and session.version != expected_version:
                    raise HorizonConflict(
                        f"session version conflict: expected {expected_version}, "
                        f"current is {session.version}"
                    )
                if session.status in TERMINAL_SESSION_STATUSES:
                    raise HorizonConflict("session is terminal")
                if session.status is not SessionStatus.ACTIVE:
                    raise HorizonConflict(f"session is {session.status.value}")
                if session.steps_used >= session.max_steps:
                    raise HorizonConflict("step budget exhausted")
                step_row = self._fetch_step(db, scope_values, session_text, step_text)
                if step_row is None:
                    raise HorizonNotFound("horizon step not found")
                step = self._row_step(step_row)
                if step.status is not StepStatus.PENDING:
                    raise HorizonConflict(f"step is already {step.status.value}")
                if step.attempts >= session.max_attempts:
                    raise HorizonConflict("max attempts reached for step")
                attempts = step.attempts + 1
                steps_used = session.steps_used + 1
                result_payload = canonical_json(
                    {
                        "result": result_value,
                        "invocation_receipt": receipt_value,
                    }
                )
                started = step.started_at or now_iso
                completed = (
                    now_iso
                    if status_value in {"completed", "failed", "blocked", "skipped"}
                    else None
                )
                db.execute(
                    "UPDATE horizon_steps SET status=?, attempts=?, result_json=?, "
                    "error=?, started_at=?, completed_at=? WHERE tenant_id=? AND "
                    "workspace_id=? AND user_id=? AND session_id=? AND step_id=?",
                    (
                        status_value,
                        attempts,
                        result_payload,
                        error_text or None,
                        started,
                        completed,
                        *scope_values,
                        session_text,
                        step_text,
                    ),
                )
                new_status = SessionStatus.ACTIVE
                if status_value in {"failed", "blocked"}:
                    new_status = SessionStatus.BLOCKED
                else:
                    steps = self._steps_locked(db, scope_values, session_text)
                    if all(
                        item.status in {StepStatus.COMPLETED, StepStatus.SKIPPED} for item in steps
                    ):
                        new_status = SessionStatus.COMPLETED
                new_version = session.version + 1
                db.execute(
                    "UPDATE horizon_sessions SET status=?, steps_used=?, version=?, "
                    "updated_at=? WHERE tenant_id=? AND workspace_id=? AND "
                    "user_id=? AND session_id=?",
                    (
                        new_status.value,
                        steps_used,
                        new_version,
                        now_iso,
                        *scope_values,
                        session_text,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    session_text,
                    step_text,
                    "step_recorded",
                    actor_kind,
                    actor_id,
                    {
                        "status": status_value,
                        "attempts": attempts,
                        "steps_used": steps_used,
                        "session_status": new_status.value,
                    },
                    now_iso,
                )
                if new_status is SessionStatus.COMPLETED:
                    self._event(
                        db,
                        scope_values,
                        session_text,
                        None,
                        "session_completed",
                        actor_kind,
                        actor_id,
                        {"steps_used": steps_used},
                        now_iso,
                    )
                updated_row = self._fetch_session(db, scope_values, session_text)
                db.commit()
                return self._session_info_locked(db, scope_values, updated_row)
            except Exception:
                db.rollback()
                raise

    def retry_step(
        self,
        scope: CognitionScope,
        session_id: str,
        step_id: str,
        *,
        note: str = "",
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        session_text = self._clean(session_id, "session_id", 64, required=True)
        step_text = self._clean(step_id, "step_id", 64, required=True)
        note_text = self._clean(note, "note", 2_000)
        now_iso = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                session_row = self._fetch_session(db, scope_values, session_text)
                if session_row is None:
                    raise HorizonNotFound("horizon session not found")
                session = self._row_session(session_row)
                if session.status in TERMINAL_SESSION_STATUSES:
                    raise HorizonConflict("session is terminal")
                step_row = self._fetch_step(db, scope_values, session_text, step_text)
                if step_row is None:
                    raise HorizonNotFound("horizon step not found")
                step = self._row_step(step_row)
                if step.status not in {StepStatus.FAILED, StepStatus.BLOCKED}:
                    raise HorizonConflict("only failed/blocked steps can be retried")
                if step.attempts >= session.max_attempts:
                    raise HorizonConflict("max attempts reached for step")
                if session.steps_used >= session.max_steps:
                    raise HorizonConflict("step budget exhausted")
                db.execute(
                    "UPDATE horizon_steps SET status=?, error=NULL, completed_at=NULL "
                    "WHERE tenant_id=? AND workspace_id=? AND user_id=? AND "
                    "session_id=? AND step_id=?",
                    (
                        StepStatus.PENDING.value,
                        *scope_values,
                        session_text,
                        step_text,
                    ),
                )
                new_version = session.version + 1
                db.execute(
                    "UPDATE horizon_sessions SET status=?, version=?, updated_at=? "
                    "WHERE tenant_id=? AND workspace_id=? AND user_id=? AND "
                    "session_id=?",
                    (
                        SessionStatus.ACTIVE.value,
                        new_version,
                        now_iso,
                        *scope_values,
                        session_text,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    session_text,
                    step_text,
                    "step_retried",
                    actor_kind,
                    actor_id,
                    {"note": note_text, "version": new_version},
                    now_iso,
                )
                updated_row = self._fetch_session(db, scope_values, session_text)
                db.commit()
                return self._session_info_locked(db, scope_values, updated_row)
            except Exception:
                db.rollback()
                raise

    def update_session_status(
        self,
        scope: CognitionScope,
        session_id: str,
        action: str,
        *,
        note: str = "",
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        session_text = self._clean(session_id, "session_id", 64, required=True)
        action_value = str(action or "").strip().lower()
        if action_value not in {"pause", "resume", "cancel"}:
            raise CognitionValidationError(f"unsupported session action: {action}")
        note_text = self._clean(note, "note", 2_000)
        now_iso = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_session(db, scope_values, session_text)
                if row is None:
                    raise HorizonNotFound("horizon session not found")
                session = self._row_session(row)
                if action_value == "pause":
                    if session.status in TERMINAL_SESSION_STATUSES:
                        raise HorizonConflict("session is terminal")
                    if session.status is SessionStatus.PAUSED:
                        db.commit()
                        return self._session_info_locked(db, scope_values, row)
                    target = SessionStatus.PAUSED
                    event_type = "session_paused"
                elif action_value == "resume":
                    if session.status in TERMINAL_SESSION_STATUSES:
                        raise HorizonConflict("session is terminal")
                    if session.status is SessionStatus.ACTIVE:
                        db.commit()
                        return self._session_info_locked(db, scope_values, row)
                    target = SessionStatus.ACTIVE
                    event_type = "session_resumed"
                else:
                    if session.status is SessionStatus.CANCELLED:
                        raise HorizonConflict("session is already cancelled")
                    if session.status is SessionStatus.COMPLETED:
                        raise HorizonConflict("session is already completed")
                    target = SessionStatus.CANCELLED
                    event_type = "session_cancelled"
                new_version = session.version + 1
                db.execute(
                    "UPDATE horizon_sessions SET status=?, version=?, updated_at=? "
                    "WHERE tenant_id=? AND workspace_id=? AND user_id=? AND "
                    "session_id=?",
                    (
                        target.value,
                        new_version,
                        now_iso,
                        *scope_values,
                        session_text,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    session_text,
                    None,
                    event_type,
                    actor_kind,
                    actor_id,
                    {"note": note_text, "version": new_version},
                    now_iso,
                )
                updated = self._fetch_session(db, scope_values, session_text)
                db.commit()
                return self._session_info_locked(db, scope_values, updated)
            except Exception:
                db.rollback()
                raise

    def record_checkpoint(
        self,
        scope: CognitionScope,
        session_id: str,
        *,
        note: str,
        state: Mapping[str, Any] | None = None,
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        session_text = self._clean(session_id, "session_id", 64, required=True)
        note_text = self._clean(note, "note", 2_000, required=True)
        state_value = validate_json_mapping(state or {}, field="state", max_bytes=_MAX_RESULT_BYTES)
        now_iso = self._now_iso()
        checkpoint_id = f"hzcp_{uuid.uuid4().hex[:16]}"
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_session(db, scope_values, session_text)
                if row is None:
                    raise HorizonNotFound("horizon session not found")
                session = self._row_session(row)
                steps = self._steps_locked(db, scope_values, session_text)
                snapshot = {
                    "session": session.to_dict(),
                    "steps": [step.to_dict() for step in steps],
                    "progress": self._progress(session, steps),
                    "state": state_value,
                }
                content_hash = sha256_text(canonical_json(snapshot) + "\x00" + note_text)
                db.execute(
                    "INSERT INTO horizon_checkpoints("
                    "tenant_id, workspace_id, user_id, session_id, checkpoint_id, "
                    "note, state_json, snapshot_json, content_hash, "
                    "created_by_kind, created_by_id, created_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        *scope_values,
                        session_text,
                        checkpoint_id,
                        note_text,
                        canonical_json(state_value),
                        canonical_json(snapshot),
                        content_hash,
                        actor_kind,
                        actor_id,
                        now_iso,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    session_text,
                    None,
                    "checkpoint_recorded",
                    actor_kind,
                    actor_id,
                    {"checkpoint_id": checkpoint_id, "content_hash": content_hash},
                    now_iso,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return {
            "checkpoint_id": checkpoint_id,
            "session_id": session_text,
            "note": note_text,
            "state": state_value,
            "content_hash": content_hash,
            "session_version": session.version,
            "created_at": now_iso,
            "protocol_version": PROTOCOL_VERSION,
        }

    @staticmethod
    def _checkpoint_row(row: sqlite3.Row, *, include_snapshot: bool = False) -> dict[str, Any]:
        payload = {
            "checkpoint_id": row["checkpoint_id"],
            "session_id": row["session_id"],
            "note": row["note"],
            "state": dict(json.loads(row["state_json"] or "{}")),
            "content_hash": row["content_hash"],
            "created_by_kind": row["created_by_kind"],
            "created_by_id": row["created_by_id"],
            "created_at": row["created_at"],
            "protocol_version": PROTOCOL_VERSION,
        }
        if include_snapshot:
            payload["snapshot"] = dict(json.loads(row["snapshot_json"] or "{}"))
        return payload

    def list_checkpoints(
        self, scope: CognitionScope, session_id: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        scope_values = self._scope(scope)
        session_text = self._clean(session_id, "session_id", 64, required=True)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise CognitionValidationError("limit must be between 1 and 100")
        with self._lock:
            db = self._connect()
            if self._fetch_session(db, scope_values, session_text) is None:
                raise HorizonNotFound("horizon session not found")
            rows = db.execute(
                "SELECT * FROM horizon_checkpoints WHERE tenant_id=? AND "
                "workspace_id=? AND user_id=? AND session_id=? "
                "ORDER BY created_at DESC, checkpoint_id DESC LIMIT ?",
                (*scope_values, session_text, limit),
            ).fetchall()
        return [self._checkpoint_row(row) for row in rows]

    def list_events(
        self,
        scope: CognitionScope,
        session_id: str,
        *,
        limit: int = 100,
        after: int = 0,
    ) -> list[dict[str, Any]]:
        scope_values = self._scope(scope)
        session_text = self._clean(session_id, "session_id", 64, required=True)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise CognitionValidationError("limit must be between 1 and 200")
        if not isinstance(after, int) or isinstance(after, bool) or after < 0:
            raise CognitionValidationError("after must be a non-negative integer")
        with self._lock:
            db = self._connect()
            if self._fetch_session(db, scope_values, session_text) is None:
                raise HorizonNotFound("horizon session not found")
            rows = db.execute(
                "SELECT * FROM horizon_events WHERE tenant_id=? AND "
                "workspace_id=? AND user_id=? AND session_id=? AND event_id>? "
                "ORDER BY event_id ASC LIMIT ?",
                (*scope_values, session_text, after, limit),
            ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "session_id": row["session_id"],
                "step_id": row["step_id"],
                "event_type": row["event_type"],
                "actor_kind": row["actor_kind"],
                "actor_id": row["actor_id"],
                "data": dict(json.loads(row["data_json"] or "{}")),
                "created_at": row["created_at"],
                "protocol_version": PROTOCOL_VERSION,
            }
            for row in rows
        ]

    def resume_info(self, scope: CognitionScope, session_id: str) -> dict[str, Any]:
        scope_values = self._scope(scope)
        session_text = self._clean(session_id, "session_id", 64, required=True)
        with self._lock:
            db = self._connect()
            row = self._fetch_session(db, scope_values, session_text)
            if row is None:
                raise HorizonNotFound("horizon session not found")
            info = self._session_info_locked(db, scope_values, row)
            checkpoint_rows = db.execute(
                "SELECT * FROM horizon_checkpoints WHERE tenant_id=? AND "
                "workspace_id=? AND user_id=? AND session_id=? "
                "ORDER BY created_at DESC, checkpoint_id DESC LIMIT 20",
                (*scope_values, session_text),
            ).fetchall()
            checkpoint_total = int(
                db.execute(
                    "SELECT COUNT(*) FROM horizon_checkpoints WHERE tenant_id=? "
                    "AND workspace_id=? AND user_id=? AND session_id=?",
                    (*scope_values, session_text),
                ).fetchone()[0]
            )
            event_rows = db.execute(
                "SELECT * FROM horizon_events WHERE tenant_id=? AND "
                "workspace_id=? AND user_id=? AND session_id=? "
                "ORDER BY event_id DESC LIMIT 10",
                (*scope_values, session_text),
            ).fetchall()
        checkpoints = [self._checkpoint_row(item) for item in checkpoint_rows]
        events = [
            {
                "event_id": item["event_id"],
                "step_id": item["step_id"],
                "event_type": item["event_type"],
                "actor_kind": item["actor_kind"],
                "actor_id": item["actor_id"],
                "data": dict(json.loads(item["data_json"] or "{}")),
                "created_at": item["created_at"],
            }
            for item in reversed(event_rows)
        ]
        return {
            **info,
            "latest_checkpoint": checkpoints[0] if checkpoints else None,
            "checkpoints": checkpoints,
            "checkpoints_count": checkpoint_total,
            "recent_events": events,
            "resumed": True,
            "restored_from": "durable_horizon_state",
            "note": (
                "recovered plan/progress/evidence only; executing the next step "
                "still requires the normal gated action and approval"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }


__all__ = ["HorizonStore", "PROTOCOL_VERSION"]
