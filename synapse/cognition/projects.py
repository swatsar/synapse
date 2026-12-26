"""Durable long-horizon project state for the ACA cognitive shell.

Projects track phases, explicit progress, links to task-board tasks, append-only
events and recoverable checkpoints (decisions, changed artifacts, test evidence
and open questions). Everything is scoped by ``(tenant_id, workspace_id,
user_id)`` and stored in SQLite WAL.

This is state/coordination only: it never executes a task, resumes a process,
or grants capabilities. Linked task ids are resolved against the task board by
the HTTP adapter; the store itself remains storage-only.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from synapse.cognition.models import (
    CognitionConflict,
    CognitionNotFound,
    CognitionScope,
    CognitionValidationError,
    CognitiveProject,
    PHASE_STATUSES,
    PROTOCOL_VERSION,
    PhaseStatus,
    ProjectPhase,
    ProjectStatus,
    PROJECT_TERMINAL_STATUSES,
    can_transition_project,
)
from synapse.cognition.validation import (
    canonical_json,
    clean_text,
    sha256_text,
    utc_datetime,
    validate_json_mapping,
)

_MAX_PHASES = 32
_MAX_TASKS_PER_PHASE = 256
_MAX_TITLE_CHARS = 240
_MAX_OBJECTIVE_CHARS = 20_000
_MAX_PHASE_NAME_CHARS = 200
_MAX_PHASE_NOTE_CHARS = 2_000
_MAX_ACCEPTANCE_ITEMS = 20
_MAX_ACCEPTANCE_CHARS = 500
_MAX_METADATA_BYTES = 32 * 1024
_MAX_CHECKPOINT_STATE_BYTES = 64 * 1024
_MAX_CHECKPOINT_NOTE_CHARS = 4_000
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_PHASE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_BOARD_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_TASK_WEIGHTS = {
    "completed": 1.0,
    "submitted": 0.75,
    "claimed": 0.5,
    "open": 0.0,
    "cancelled": 0.0,
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _string_list(
    values: Any,
    field: str,
    *,
    max_items: int,
    max_chars: int,
    unique: bool = True,
) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise CognitionValidationError(f"{field} must be a list of strings")
    result: list[str] = []
    for item in values:
        text = clean_text(item, field, max_chars, required=True)
        if unique and text in result:
            continue
        result.append(text)
    if len(result) > max_items:
        raise CognitionValidationError(f"{field} allows at most {max_items} items")
    return tuple(result)


def _validate_phase(value: Any, position: int) -> ProjectPhase:
    if isinstance(value, ProjectPhase):
        value = value.to_dict()
    if not isinstance(value, Mapping):
        raise CognitionValidationError("each phase must be an object")
    phase_id = clean_text(
        value.get("phase_id") or f"ph_{uuid.uuid4().hex[:12]}",
        "phase_id",
        64,
        required=True,
    )
    if not _PHASE_ID_RE.fullmatch(phase_id):
        raise CognitionValidationError("invalid phase_id")
    name = clean_text(value.get("name"), "phase.name", _MAX_PHASE_NAME_CHARS, required=True)
    status_raw = str(value.get("status") or PhaseStatus.PENDING.value).strip().lower()
    if status_raw not in PHASE_STATUSES:
        raise CognitionValidationError(f"unsupported phase status: {status_raw}")
    progress = value.get("progress", 0.0)
    if not isinstance(progress, (int, float)) or isinstance(progress, bool):
        raise CognitionValidationError("phase.progress must be a number")
    progress_value = float(progress)
    if not 0.0 <= progress_value <= 1.0:
        raise CognitionValidationError("phase.progress must be between 0 and 1")
    weight = value.get("weight", 1.0)
    if not isinstance(weight, (int, float)) or isinstance(weight, bool):
        raise CognitionValidationError("phase.weight must be a number")
    weight_value = float(weight)
    if not 0.0 < weight_value <= 10.0:
        raise CognitionValidationError("phase.weight must be between 0 and 10")
    task_ids = _string_list(
        value.get("task_ids"),
        "phase.task_ids",
        max_items=_MAX_TASKS_PER_PHASE,
        max_chars=128,
    )
    for task_id in task_ids:
        if not _ID_RE.fullmatch(task_id):
            raise CognitionValidationError("invalid task_id in phase.task_ids")
    acceptance = _string_list(
        value.get("acceptance"),
        "phase.acceptance",
        max_items=_MAX_ACCEPTANCE_ITEMS,
        max_chars=_MAX_ACCEPTANCE_CHARS,
        unique=False,
    )
    note = clean_text(value.get("note"), "phase.note", _MAX_PHASE_NOTE_CHARS)
    return ProjectPhase(
        phase_id=phase_id,
        name=name,
        position=position,
        status=PhaseStatus(status_raw),
        progress=round(progress_value, 4),
        weight=weight_value,
        task_ids=task_ids,
        acceptance=acceptance,
        note=note,
    )


def project_progress(
    project: CognitiveProject,
    task_statuses: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute project progress from explicit phase values and linked tasks."""
    statuses: dict[str, str] = {}
    if task_statuses is not None:
        for task_id, raw in task_statuses.items():
            status = raw.value if hasattr(raw, "value") else str(raw or "open")
            statuses[str(task_id)] = status.strip().lower() or "open"
    phase_rows: list[dict[str, Any]] = []
    linked_ids: set[str] = set()
    total_weight = 0.0
    weighted_sum = 0.0
    for phase in project.phases:
        linked = list(phase.task_ids)
        linked_ids.update(linked)
        if linked and task_statuses is not None:
            weights = [_TASK_WEIGHTS.get(statuses.get(task_id, "open"), 0.0) for task_id in linked]
            progress = sum(weights) / len(weights)
            source = "tasks"
            done = sum(1 for value in weights if value >= 1.0)
            in_progress = sum(1 for value in weights if 0.0 < value < 1.0)
        else:
            progress = phase.progress
            source = "explicit"
            done = 0
            in_progress = 0
        total_weight += phase.weight
        weighted_sum += phase.weight * progress
        phase_rows.append(
            {
                **phase.to_dict(),
                "computed_progress": round(progress, 4),
                "progress_source": source,
                "task_total": len(linked),
                "task_done": done,
                "task_in_progress": in_progress,
            }
        )
    outcome = round(weighted_sum / total_weight, 4) if total_weight > 0 else 0.0
    task_done = sum(1 for task_id in linked_ids if statuses.get(task_id) == "completed")
    task_active = sum(
        1 for task_id in linked_ids if statuses.get(task_id) in {"claimed", "submitted"}
    )
    completed_phases = sum(1 for phase in project.phases if phase.status is PhaseStatus.COMPLETED)
    return {
        "overall_progress": outcome,
        "phases": phase_rows,
        "phase_count": len(project.phases),
        "completed_phases": completed_phases,
        "tasks_total": len(linked_ids),
        "tasks_done": task_done,
        "tasks_in_progress": task_active,
        "note": (
            "progress computed from stored phase values and linked task-board "
            "statuses; it is descriptive and grants no execution authority"
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


class ProjectStateStore:
    """SQLite-backed durable project state, checkpoints and resume context."""

    protocol_version: str = PROTOCOL_VERSION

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
    # Connection / helpers
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        return utc_datetime(self._clock())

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
                CREATE TABLE IF NOT EXISTS cognition_projects(
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    status TEXT NOT NULL,
                    board_id TEXT NOT NULL,
                    external_ref TEXT,
                    phases_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    created_by_kind TEXT NOT NULL,
                    created_by_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, workspace_id, user_id, project_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_cognition_projects_external_ref
                    ON cognition_projects(
                        tenant_id, workspace_id, user_id, external_ref
                    )
                    WHERE external_ref IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_cognition_projects_scope
                    ON cognition_projects(
                        tenant_id, workspace_id, user_id, status, updated_at DESC
                    );
                CREATE TABLE IF NOT EXISTS cognition_project_events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor_kind TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_cognition_project_events_scope
                    ON cognition_project_events(
                        tenant_id, workspace_id, user_id, project_id, event_id
                    );
                CREATE TABLE IF NOT EXISTS cognition_project_checkpoints(
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    checkpoint_id TEXT NOT NULL,
                    note TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    project_snapshot_json TEXT NOT NULL,
                    project_version INTEGER NOT NULL,
                    content_hash TEXT NOT NULL,
                    created_by_kind TEXT NOT NULL,
                    created_by_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (
                        tenant_id, workspace_id, user_id, project_id, checkpoint_id
                    )
                );
                CREATE INDEX IF NOT EXISTS idx_cognition_checkpoints_scope
                    ON cognition_project_checkpoints(
                        tenant_id, workspace_id, user_id, project_id, created_at DESC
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
    def _clean(
        value: Any,
        field: str,
        max_len: int,
        *,
        required: bool = False,
    ) -> str:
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
        project_id: str,
        event_type: str,
        actor_kind: str,
        actor_id: str,
        data: Mapping[str, Any],
        created_at: str,
    ) -> None:
        db.execute(
            "INSERT INTO cognition_project_events("
            "tenant_id, workspace_id, user_id, project_id, event_type, "
            "actor_kind, actor_id, data_json, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (
                *scope,
                project_id,
                event_type,
                actor_kind,
                actor_id,
                canonical_json(dict(data)),
                created_at,
            ),
        )

    def _row_to_project(self, row: sqlite3.Row) -> CognitiveProject:
        phases = tuple(
            _validate_phase(item, index)
            for index, item in enumerate(json.loads(row["phases_json"] or "[]"))
        )
        return CognitiveProject(
            project_id=row["project_id"],
            tenant_id=row["tenant_id"],
            workspace_id=row["workspace_id"],
            user_id=row["user_id"],
            title=row["title"],
            objective=row["objective"],
            status=ProjectStatus(row["status"]),
            board_id=row["board_id"],
            external_ref=row["external_ref"],
            phases=phases,
            metadata=dict(json.loads(row["metadata_json"] or "{}")),
            version=int(row["version"]),
            created_by_kind=row["created_by_kind"],
            created_by_id=row["created_by_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _checkpoint_dict(row: sqlite3.Row, *, include_snapshot: bool = False) -> dict[str, Any]:
        payload = {
            "checkpoint_id": row["checkpoint_id"],
            "project_id": row["project_id"],
            "note": row["note"],
            "state": dict(json.loads(row["state_json"] or "{}")),
            "project_version": int(row["project_version"]),
            "content_hash": row["content_hash"],
            "created_by_kind": row["created_by_kind"],
            "created_by_id": row["created_by_id"],
            "created_at": row["created_at"],
            "protocol_version": PROTOCOL_VERSION,
        }
        if include_snapshot:
            payload["project_snapshot"] = dict(json.loads(row["project_snapshot_json"] or "{}"))
        return payload

    @staticmethod
    def _fetch_project_row(
        db: sqlite3.Connection,
        scope: tuple[str, str, str],
        project_id: str,
    ) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM cognition_projects WHERE tenant_id=? AND "
            "workspace_id=? AND user_id=? AND project_id=?",
            (*scope, project_id),
        ).fetchone()

    @staticmethod
    def _check_version(project: CognitiveProject, expected_version: int | None) -> None:
        if expected_version is None:
            return
        if (
            not isinstance(expected_version, int)
            or isinstance(expected_version, bool)
            or expected_version < 1
        ):
            raise CognitionValidationError("expected_version must be a positive integer")
        if project.version != expected_version:
            raise CognitionConflict(
                f"project version conflict: expected {expected_version}, "
                f"current is {project.version}"
            )

    # ------------------------------------------------------------------
    # Project lifecycle
    # ------------------------------------------------------------------
    def create_project(
        self,
        scope: CognitionScope,
        *,
        title: str,
        objective: str,
        phases: Sequence[Mapping[str, Any] | ProjectPhase] | None = None,
        board_id: str = "default",
        external_ref: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        created_by_kind: str = "operator",
        created_by_id: str = "",
        project_id: str | None = None,
    ) -> tuple[CognitiveProject, bool]:
        scope_values = self._scope(scope)
        title_text = self._clean(title, "title", _MAX_TITLE_CHARS, required=True)
        objective_text = self._clean(objective, "objective", _MAX_OBJECTIVE_CHARS, required=True)
        board_text = self._clean(board_id or "default", "board_id", 64, required=True)
        if not _BOARD_RE.fullmatch(board_text):
            raise CognitionValidationError("invalid board_id")
        external_text = self._clean(external_ref, "external_ref", 200) or None
        metadata_value = validate_json_mapping(
            metadata or {}, field="metadata", max_bytes=_MAX_METADATA_BYTES
        )
        if phases is None:
            raw_phases: Sequence[Any] = ()
        elif isinstance(phases, (str, bytes)) or not isinstance(phases, Sequence):
            raise CognitionValidationError("phases must be a list")
        else:
            raw_phases = phases
        if len(raw_phases) > _MAX_PHASES:
            raise CognitionValidationError(f"at most {_MAX_PHASES} phases are allowed")
        parsed_phases: list[ProjectPhase] = []
        seen_phase_ids: set[str] = set()
        seen_task_ids: set[str] = set()
        for index, item in enumerate(raw_phases):
            phase = _validate_phase(item, index)
            if phase.phase_id in seen_phase_ids:
                raise CognitionValidationError(f"duplicate phase_id: {phase.phase_id}")
            seen_phase_ids.add(phase.phase_id)
            for task_id in phase.task_ids:
                if task_id in seen_task_ids:
                    raise CognitionValidationError(
                        f"task {task_id} is linked to more than one phase"
                    )
                seen_task_ids.add(task_id)
            parsed_phases.append(phase)
        new_project_id = (
            self._clean(project_id, "project_id", 64, required=True)
            if project_id is not None
            else f"proj_{uuid.uuid4().hex[:16]}"
        )
        if not _PHASE_ID_RE.fullmatch(new_project_id):
            raise CognitionValidationError("invalid project_id")
        created_by_kind_text = (
            self._clean(created_by_kind, "created_by_kind", 32, required=True) or "operator"
        )
        created_by_id_text = self._clean(created_by_id, "created_by_id", 200)
        now_iso = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                if external_text is not None:
                    existing = db.execute(
                        "SELECT * FROM cognition_projects WHERE tenant_id=? "
                        "AND workspace_id=? AND user_id=? AND external_ref=?",
                        (*scope_values, external_text),
                    ).fetchone()
                    if existing is not None:
                        db.commit()
                        return self._row_to_project(existing), False
                db.execute(
                    "INSERT INTO cognition_projects("
                    "tenant_id, workspace_id, user_id, project_id, title, "
                    "objective, status, board_id, external_ref, phases_json, "
                    "metadata_json, version, created_by_kind, created_by_id, "
                    "created_at, updated_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        *scope_values,
                        new_project_id,
                        title_text,
                        objective_text,
                        ProjectStatus.ACTIVE.value,
                        board_text,
                        external_text,
                        json.dumps(
                            [phase.to_dict() for phase in parsed_phases],
                            ensure_ascii=False,
                        ),
                        canonical_json(metadata_value),
                        1,
                        created_by_kind_text,
                        created_by_id_text,
                        now_iso,
                        now_iso,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    new_project_id,
                    "project_created",
                    created_by_kind_text,
                    created_by_id_text,
                    {
                        "title": title_text,
                        "phases": len(parsed_phases),
                        "board_id": board_text,
                    },
                    now_iso,
                )
                row = self._fetch_project_row(db, scope_values, new_project_id)
                db.commit()
                return self._row_to_project(row), True
            except Exception:
                db.rollback()
                raise

    def get_project(self, scope: CognitionScope, project_id: str) -> CognitiveProject | None:
        scope_values = self._scope(scope)
        project_id_text = self._clean(project_id, "project_id", 64, required=True)
        with self._lock:
            row = self._fetch_project_row(self._connect(), scope_values, project_id_text)
        return self._row_to_project(row) if row is not None else None

    def list_projects(
        self,
        scope: CognitionScope,
        *,
        status: str | ProjectStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[CognitiveProject], int]:
        scope_values = self._scope(scope)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise CognitionValidationError("limit must be between 1 and 200")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise CognitionValidationError("offset must be a non-negative integer")
        clauses = ["tenant_id=?", "workspace_id=?", "user_id=?"]
        params: list[Any] = list(scope_values)
        if status is not None:
            status_value = (
                (status.value if isinstance(status, ProjectStatus) else str(status)).strip().lower()
            )
            try:
                ProjectStatus(status_value)
            except ValueError as exc:
                raise CognitionValidationError(f"unsupported project status: {status}") from exc
            clauses.append("status=?")
            params.append(status_value)
        where = " AND ".join(clauses)
        with self._lock:
            db = self._connect()
            total = int(
                db.execute(
                    # Only fixed predicates are joined. All values are bound.
                    f"SELECT COUNT(*) FROM cognition_projects WHERE {where}",  # nosec B608
                    params,
                ).fetchone()[0]
            )
            rows = db.execute(
                # Only fixed predicates are joined. All values are bound.
                f"SELECT * FROM cognition_projects WHERE {where} "  # nosec B608
                "ORDER BY updated_at DESC, project_id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [self._row_to_project(row) for row in rows], total

    def update_phase(
        self,
        scope: CognitionScope,
        project_id: str,
        phase_id: str,
        *,
        status: str | PhaseStatus | None = None,
        progress: float | None = None,
        name: str | None = None,
        note: str | None = None,
        expected_version: int | None = None,
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> CognitiveProject:
        scope_values = self._scope(scope)
        project_id_text = self._clean(project_id, "project_id", 64, required=True)
        phase_id_text = self._clean(phase_id, "phase_id", 64, required=True)
        updates: dict[str, Any] = {}
        if status is not None:
            status_value = (
                (status.value if isinstance(status, PhaseStatus) else str(status)).strip().lower()
            )
            if status_value not in PHASE_STATUSES:
                raise CognitionValidationError(f"unsupported phase status: {status}")
            updates["status"] = status_value
        if progress is not None:
            if not isinstance(progress, (int, float)) or isinstance(progress, bool):
                raise CognitionValidationError("progress must be a number")
            progress_value = float(progress)
            if not 0.0 <= progress_value <= 1.0:
                raise CognitionValidationError("progress must be between 0 and 1")
            updates["progress"] = round(progress_value, 4)
        if name is not None:
            updates["name"] = self._clean(name, "name", _MAX_PHASE_NAME_CHARS, required=True)
        if note is not None:
            updates["note"] = self._clean(note, "note", _MAX_PHASE_NOTE_CHARS)
        if not updates:
            raise CognitionValidationError("no phase fields supplied to update")
        now_iso = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_project_row(db, scope_values, project_id_text)
                if row is None:
                    raise CognitionNotFound("project not found")
                project = self._row_to_project(row)
                self._check_version(project, expected_version)
                if project.status in PROJECT_TERMINAL_STATUSES:
                    raise CognitionConflict("project is terminal")
                phases = [dict(phase.to_dict()) for phase in project.phases]
                target = next(
                    (item for item in phases if item["phase_id"] == phase_id_text),
                    None,
                )
                if target is None:
                    raise CognitionNotFound("project phase not found")
                for key, value in updates.items():
                    target[key] = value
                new_version = project.version + 1
                db.execute(
                    "UPDATE cognition_projects SET phases_json=?, version=?, "
                    "updated_at=? WHERE tenant_id=? AND workspace_id=? AND "
                    "user_id=? AND project_id=?",
                    (
                        json.dumps(phases, ensure_ascii=False),
                        new_version,
                        now_iso,
                        *scope_values,
                        project_id_text,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    project_id_text,
                    "phase_updated",
                    actor_kind,
                    actor_id,
                    {
                        "phase_id": phase_id_text,
                        "changes": updates,
                        "version": new_version,
                    },
                    now_iso,
                )
                updated = self._fetch_project_row(db, scope_values, project_id_text)
                db.commit()
                return self._row_to_project(updated)
            except Exception:
                db.rollback()
                raise

    def update_status(
        self,
        scope: CognitionScope,
        project_id: str,
        status: str | ProjectStatus,
        *,
        note: str = "",
        expected_version: int | None = None,
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> CognitiveProject:
        scope_values = self._scope(scope)
        project_id_text = self._clean(project_id, "project_id", 64, required=True)
        status_value = (
            (status.value if isinstance(status, ProjectStatus) else str(status)).strip().lower()
        )
        try:
            target_status = ProjectStatus(status_value)
        except ValueError as exc:
            raise CognitionValidationError(f"unsupported project status: {status}") from exc
        note_text = self._clean(note, "note", _MAX_PHASE_NOTE_CHARS)
        now_iso = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_project_row(db, scope_values, project_id_text)
                if row is None:
                    raise CognitionNotFound("project not found")
                project = self._row_to_project(row)
                self._check_version(project, expected_version)
                if project.status is target_status:
                    db.commit()
                    return project
                if not can_transition_project(project.status, target_status):
                    raise CognitionConflict(
                        f"illegal project transition: "
                        f"{project.status.value} -> {target_status.value}"
                    )
                new_version = project.version + 1
                db.execute(
                    "UPDATE cognition_projects SET status=?, version=?, "
                    "updated_at=? WHERE tenant_id=? AND workspace_id=? AND "
                    "user_id=? AND project_id=?",
                    (
                        target_status.value,
                        new_version,
                        now_iso,
                        *scope_values,
                        project_id_text,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    project_id_text,
                    "status_changed",
                    actor_kind,
                    actor_id,
                    {
                        "from": project.status.value,
                        "to": target_status.value,
                        "note": note_text,
                        "version": new_version,
                    },
                    now_iso,
                )
                updated = self._fetch_project_row(db, scope_values, project_id_text)
                db.commit()
                return self._row_to_project(updated)
            except Exception:
                db.rollback()
                raise

    def link_task(
        self,
        scope: CognitionScope,
        project_id: str,
        phase_id: str,
        task_id: str,
        *,
        expected_version: int | None = None,
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> CognitiveProject:
        scope_values = self._scope(scope)
        project_id_text = self._clean(project_id, "project_id", 64, required=True)
        phase_id_text = self._clean(phase_id, "phase_id", 64, required=True)
        task_id_text = self._clean(task_id, "task_id", 128, required=True)
        if not _ID_RE.fullmatch(task_id_text):
            raise CognitionValidationError("invalid task_id")
        now_iso = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_project_row(db, scope_values, project_id_text)
                if row is None:
                    raise CognitionNotFound("project not found")
                project = self._row_to_project(row)
                self._check_version(project, expected_version)
                if project.status in PROJECT_TERMINAL_STATUSES:
                    raise CognitionConflict("project is terminal")
                phases = [dict(phase.to_dict()) for phase in project.phases]
                target = next(
                    (item for item in phases if item["phase_id"] == phase_id_text),
                    None,
                )
                if target is None:
                    raise CognitionNotFound("project phase not found")
                if task_id_text in target["task_ids"]:
                    db.commit()
                    return project
                for phase in phases:
                    if phase["phase_id"] != phase_id_text and task_id_text in phase["task_ids"]:
                        raise CognitionConflict("task is already linked to another phase")
                target["task_ids"] = [*target["task_ids"], task_id_text]
                if len(target["task_ids"]) > _MAX_TASKS_PER_PHASE:
                    raise CognitionValidationError(
                        f"a phase allows at most {_MAX_TASKS_PER_PHASE} tasks"
                    )
                new_version = project.version + 1
                db.execute(
                    "UPDATE cognition_projects SET phases_json=?, version=?, "
                    "updated_at=? WHERE tenant_id=? AND workspace_id=? AND "
                    "user_id=? AND project_id=?",
                    (
                        json.dumps(phases, ensure_ascii=False),
                        new_version,
                        now_iso,
                        *scope_values,
                        project_id_text,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    project_id_text,
                    "task_linked",
                    actor_kind,
                    actor_id,
                    {
                        "phase_id": phase_id_text,
                        "task_id": task_id_text,
                        "version": new_version,
                    },
                    now_iso,
                )
                updated = self._fetch_project_row(db, scope_values, project_id_text)
                db.commit()
                return self._row_to_project(updated)
            except Exception:
                db.rollback()
                raise

    # ------------------------------------------------------------------
    # Checkpoints, events, resume
    # ------------------------------------------------------------------
    def record_checkpoint(
        self,
        scope: CognitionScope,
        project_id: str,
        *,
        note: str,
        state: Mapping[str, Any] | None = None,
        expected_version: int | None = None,
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        project_id_text = self._clean(project_id, "project_id", 64, required=True)
        note_text = self._clean(note, "note", _MAX_CHECKPOINT_NOTE_CHARS, required=True)
        state_value = validate_json_mapping(
            state or {}, field="state", max_bytes=_MAX_CHECKPOINT_STATE_BYTES
        )
        now_iso = self._now_iso()
        checkpoint_id = f"cp_{uuid.uuid4().hex[:16]}"
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch_project_row(db, scope_values, project_id_text)
                if row is None:
                    raise CognitionNotFound("project not found")
                project = self._row_to_project(row)
                self._check_version(project, expected_version)
                snapshot = project.to_dict()
                content_hash = sha256_text(
                    canonical_json({"project": snapshot, "state": state_value, "note": note_text})
                )
                db.execute(
                    "INSERT INTO cognition_project_checkpoints("
                    "tenant_id, workspace_id, user_id, project_id, "
                    "checkpoint_id, note, state_json, project_snapshot_json, "
                    "project_version, content_hash, created_by_kind, "
                    "created_by_id, created_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        *scope_values,
                        project_id_text,
                        checkpoint_id,
                        note_text,
                        canonical_json(state_value),
                        canonical_json(snapshot),
                        project.version,
                        content_hash,
                        actor_kind,
                        actor_id,
                        now_iso,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    project_id_text,
                    "checkpoint_recorded",
                    actor_kind,
                    actor_id,
                    {
                        "checkpoint_id": checkpoint_id,
                        "content_hash": content_hash,
                        "project_version": project.version,
                    },
                    now_iso,
                )
                cp_row = db.execute(
                    "SELECT * FROM cognition_project_checkpoints WHERE "
                    "tenant_id=? AND workspace_id=? AND user_id=? AND "
                    "project_id=? AND checkpoint_id=?",
                    (*scope_values, project_id_text, checkpoint_id),
                ).fetchone()
                db.commit()
                return self._checkpoint_dict(cp_row, include_snapshot=True)
            except Exception:
                db.rollback()
                raise

    def list_checkpoints(
        self,
        scope: CognitionScope,
        project_id: str,
        *,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        scope_values = self._scope(scope)
        project_id_text = self._clean(project_id, "project_id", 64, required=True)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise CognitionValidationError("limit must be between 1 and 100")
        with self._lock:
            db = self._connect()
            if self._fetch_project_row(db, scope_values, project_id_text) is None:
                raise CognitionNotFound("project not found")
            rows = db.execute(
                "SELECT * FROM cognition_project_checkpoints WHERE "
                "tenant_id=? AND workspace_id=? AND user_id=? AND "
                "project_id=? ORDER BY created_at DESC, checkpoint_id DESC "
                "LIMIT ?",
                (*scope_values, project_id_text, limit),
            ).fetchall()
        return [self._checkpoint_dict(row) for row in rows]

    def get_checkpoint(
        self,
        scope: CognitionScope,
        project_id: str,
        checkpoint_id: str,
    ) -> dict[str, Any] | None:
        scope_values = self._scope(scope)
        project_id_text = self._clean(project_id, "project_id", 64, required=True)
        checkpoint_text = self._clean(checkpoint_id, "checkpoint_id", 128, required=True)
        with self._lock:
            row = (
                self._connect()
                .execute(
                    "SELECT * FROM cognition_project_checkpoints WHERE "
                    "tenant_id=? AND workspace_id=? AND user_id=? AND "
                    "project_id=? AND checkpoint_id=?",
                    (*scope_values, project_id_text, checkpoint_text),
                )
                .fetchone()
            )
        return self._checkpoint_dict(row, include_snapshot=True) if row is not None else None

    def list_events(
        self,
        scope: CognitionScope,
        project_id: str,
        *,
        limit: int = 100,
        after: int = 0,
    ) -> list[dict[str, Any]]:
        scope_values = self._scope(scope)
        project_id_text = self._clean(project_id, "project_id", 64, required=True)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise CognitionValidationError("limit must be between 1 and 500")
        if not isinstance(after, int) or isinstance(after, bool) or after < 0:
            raise CognitionValidationError("after must be a non-negative integer")
        with self._lock:
            db = self._connect()
            if self._fetch_project_row(db, scope_values, project_id_text) is None:
                raise CognitionNotFound("project not found")
            rows = db.execute(
                "SELECT * FROM cognition_project_events WHERE tenant_id=? "
                "AND workspace_id=? AND user_id=? AND project_id=? AND "
                "event_id>? ORDER BY event_id ASC LIMIT ?",
                (*scope_values, project_id_text, after, limit),
            ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "project_id": row["project_id"],
                "event_type": row["event_type"],
                "actor_kind": row["actor_kind"],
                "actor_id": row["actor_id"],
                "data": dict(json.loads(row["data_json"] or "{}")),
                "created_at": row["created_at"],
                "protocol_version": PROTOCOL_VERSION,
            }
            for row in rows
        ]

    def resume(
        self,
        scope: CognitionScope,
        project_id: str,
        *,
        task_statuses: Mapping[str, Any] | None = None,
        open_tasks: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        project_id_text = self._clean(project_id, "project_id", 64, required=True)
        with self._lock:
            db = self._connect()
            row = self._fetch_project_row(db, scope_values, project_id_text)
            if row is None:
                raise CognitionNotFound("project not found")
            project = self._row_to_project(row)
            checkpoint_rows = db.execute(
                "SELECT * FROM cognition_project_checkpoints WHERE "
                "tenant_id=? AND workspace_id=? AND user_id=? AND "
                "project_id=? ORDER BY created_at DESC, checkpoint_id DESC "
                "LIMIT 20",
                (*scope_values, project_id_text),
            ).fetchall()
            checkpoint_total = int(
                db.execute(
                    "SELECT COUNT(*) FROM cognition_project_checkpoints WHERE "
                    "tenant_id=? AND workspace_id=? AND user_id=? AND "
                    "project_id=?",
                    (*scope_values, project_id_text),
                ).fetchone()[0]
            )
            events = self.list_events_internal(db, scope_values, project_id_text, limit=10)
        checkpoints = [self._checkpoint_dict(item) for item in checkpoint_rows]
        progress = project_progress(project, task_statuses)
        candidates = [
            phase
            for phase in project.phases
            if phase.status not in {PhaseStatus.COMPLETED, PhaseStatus.CANCELLED}
        ]
        candidates.sort(
            key=lambda phase: (
                0 if phase.status is PhaseStatus.ACTIVE else 1,
                phase.position,
                phase.phase_id,
            )
        )
        return {
            "project": project.to_dict(),
            "progress": progress,
            "latest_checkpoint": checkpoints[0] if checkpoints else None,
            "checkpoints_count": checkpoint_total,
            "recent_events": events,
            "next_phase": candidates[0].to_dict() if candidates else None,
            "open_tasks": [dict(item) for item in (open_tasks or [])],
            "resumed": True,
            "restored_from": "durable_project_state",
            "note": (
                "recovered project context and next phase only; no work is "
                "executed and no capability is granted by resuming"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }

    @staticmethod
    def list_events_internal(
        db: sqlite3.Connection,
        scope: tuple[str, str, str],
        project_id: str,
        *,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        rows = db.execute(
            "SELECT * FROM cognition_project_events WHERE tenant_id=? AND "
            "workspace_id=? AND user_id=? AND project_id=? "
            "ORDER BY event_id DESC LIMIT ?",
            (*scope, project_id, limit),
        ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "project_id": row["project_id"],
                "event_type": row["event_type"],
                "actor_kind": row["actor_kind"],
                "actor_id": row["actor_id"],
                "data": dict(json.loads(row["data_json"] or "{}")),
                "created_at": row["created_at"],
                "protocol_version": PROTOCOL_VERSION,
            }
            for row in reversed(rows)
        ]


__all__ = [
    "PROTOCOL_VERSION",
    "ProjectStateStore",
    "project_progress",
]
