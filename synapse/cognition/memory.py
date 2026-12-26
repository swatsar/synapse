"""Durable six-kind cognitive memory with conservative consolidation.

The store implements the memory substrate of the experimental Adaptive
Cognitive Architecture (ACA):

* six explicit kinds: working, episodic, semantic, procedural, prospective and
  project memory;
* strict ``(tenant_id, workspace_id, user_id)`` isolation;
* provenance, confidence and verification state on every record;
* append-only events and soft deletion/tombstones;
* secret-pattern/key rejection and size limits;
* deterministic recall and an explicit consolidation pass that expires TTL
  entries, merges duplicates, flags contradictions and (only when requested)
  promotes *verified* episodic records to semantic/procedural memory.

It stores knowledge only. It never calls a model, trains or activates weights,
or grants capabilities. Deleting a record is a tombstone: it is not neural
unlearning and the store never claims influence has been removed from weights.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from synapse.cognition.models import (
    CognitionConflict,
    CognitionNotFound,
    CognitionScope,
    CognitionValidationError,
    CognitiveMemoryRecord,
    MEMORY_SOURCE_KINDS,
    MEMORY_VERIFICATIONS,
    MemoryKind,
    PROTOCOL_VERSION,
)
from synapse.cognition.validation import (
    canonical_json,
    clean_text,
    contains_secret_text,
    normalize_tags,
    normalize_ws,
    parse_iso,
    sha256_text,
    validate_json_mapping,
)

_MAX_CONTENT_CHARS = 20_000
_MAX_SUMMARY_CHARS = 4_000
_MAX_METADATA_BYTES = 16 * 1024
_MAX_TAG_CHARS = 64
_MAX_RECALL_QUERY = 2_000
_WORD_RE = re.compile(r"[\w-]+", re.UNICODE)
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _tokens(value: str) -> set[str]:
    return {token.lower() for token in _WORD_RE.findall(str(value or "")) if len(token) >= 2}


def _record_content_hash(
    kind: str,
    content: str,
    subject: str | None,
    predicate: str | None,
    object_value: str | None,
) -> str:
    parts = (
        kind,
        normalize_ws(content),
        normalize_ws(subject or ""),
        normalize_ws(predicate or ""),
        normalize_ws(object_value or ""),
    )
    return sha256_text("\x00".join(parts))


class CognitiveMemoryStore:
    """SQLite-backed six-kind memory store with deterministic consolidation."""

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
                CREATE TABLE IF NOT EXISTS cognition_memory(
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    memory_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    content TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    provenance TEXT NOT NULL,
                    source_kind TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    verification TEXT NOT NULL,
                    dedupe_key TEXT,
                    subject TEXT,
                    predicate TEXT,
                    object_value TEXT,
                    metadata_json TEXT NOT NULL,
                    expires_at TEXT,
                    expired_at TEXT,
                    supersedes TEXT,
                    superseded_by TEXT,
                    consolidated_from_json TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    deleted_at TEXT,
                    PRIMARY KEY (tenant_id, workspace_id, user_id, memory_id)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS idx_cognition_memory_dedupe
                    ON cognition_memory(
                        tenant_id, workspace_id, user_id, kind, dedupe_key
                    )
                    WHERE dedupe_key IS NOT NULL
                      AND superseded_by IS NULL
                      AND deleted_at IS NULL
                      AND expired_at IS NULL;
                CREATE INDEX IF NOT EXISTS idx_cognition_memory_scope
                    ON cognition_memory(
                        tenant_id, workspace_id, user_id, kind, updated_at DESC
                    );
                CREATE TABLE IF NOT EXISTS cognition_memory_conflicts(
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    conflict_id TEXT NOT NULL,
                    conflict_key TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    predicate TEXT NOT NULL,
                    candidates_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    resolution_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, workspace_id, user_id, conflict_id)
                );
                CREATE INDEX IF NOT EXISTS idx_cognition_conflicts_status
                    ON cognition_memory_conflicts(
                        tenant_id, workspace_id, user_id, status, updated_at DESC
                    );
                CREATE TABLE IF NOT EXISTS cognition_memory_events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    memory_id TEXT,
                    event_type TEXT NOT NULL,
                    actor_kind TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_cognition_memory_events_scope
                    ON cognition_memory_events(
                        tenant_id, workspace_id, user_id, event_id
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
        tenant_id = self._clean(scope.tenant_id, "tenant_id", 128, required=True)
        workspace_id = self._clean(scope.workspace_id, "workspace_id", 1024, required=True)
        user_id = self._clean(scope.user_id, "user_id", 256, required=True)
        return tenant_id, workspace_id, user_id

    @staticmethod
    def _kind(value: str | MemoryKind) -> MemoryKind:
        if isinstance(value, MemoryKind):
            return value
        try:
            return MemoryKind(str(value))
        except ValueError as exc:
            raise CognitionValidationError(f"unsupported memory kind: {value}") from exc

    @staticmethod
    def _event(
        db: sqlite3.Connection,
        scope: tuple[str, str, str],
        memory_id: str | None,
        event_type: str,
        actor_kind: str,
        actor_id: str,
        data: Mapping[str, Any],
        created_at: str,
    ) -> None:
        db.execute(
            "INSERT INTO cognition_memory_events("
            "tenant_id, workspace_id, user_id, memory_id, event_type, "
            "actor_kind, actor_id, data_json, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (
                *scope,
                memory_id,
                event_type,
                actor_kind,
                actor_id,
                canonical_json(dict(data)),
                created_at,
            ),
        )

    def _row_to_record(self, row: sqlite3.Row) -> CognitiveMemoryRecord:
        return CognitiveMemoryRecord(
            memory_id=row["memory_id"],
            tenant_id=row["tenant_id"],
            workspace_id=row["workspace_id"],
            user_id=row["user_id"],
            kind=MemoryKind(row["kind"]),
            content=row["content"],
            summary=row["summary"],
            provenance=row["provenance"],
            source_kind=row["source_kind"],
            source_id=row["source_id"],
            tags=tuple(json.loads(row["tags_json"] or "[]")),
            confidence=float(row["confidence"]),
            verification=row["verification"],
            dedupe_key=row["dedupe_key"],
            subject=row["subject"],
            predicate=row["predicate"],
            object_value=row["object_value"],
            metadata=dict(json.loads(row["metadata_json"] or "{}")),
            expires_at=row["expires_at"],
            expired_at=row["expired_at"],
            supersedes=row["supersedes"],
            superseded_by=row["superseded_by"],
            consolidated_from=tuple(json.loads(row["consolidated_from_json"] or "[]")),
            content_hash=row["content_hash"],
            revision=int(row["revision"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            deleted_at=row["deleted_at"],
        )

    @staticmethod
    def _row_to_conflict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "conflict_id": row["conflict_id"],
            "conflict_key": row["conflict_key"],
            "subject": row["subject"],
            "predicate": row["predicate"],
            "candidates": list(json.loads(row["candidates_json"] or "[]")),
            "status": row["status"],
            "resolution": dict(json.loads(row["resolution_json"] or "{}")),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "protocol_version": PROTOCOL_VERSION,
        }

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------
    def remember(
        self,
        scope: CognitionScope,
        kind: str | MemoryKind,
        content: str,
        *,
        summary: str = "",
        provenance: str = "",
        source_kind: str = "operator",
        source_id: str = "",
        tags: Iterable[str] | None = None,
        confidence: float = 0.5,
        verification: str = "unverified",
        dedupe_key: str | None = None,
        subject: str | None = None,
        predicate: str | None = None,
        object_value: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        ttl_seconds: float | None = None,
        expires_at: str | None = None,
        actor_kind: str = "system",
        actor_id: str = "system",
    ) -> tuple[CognitiveMemoryRecord, bool]:
        scope_values = self._scope(scope)
        memory_kind = self._kind(kind)
        content_text = self._clean(content, "content", _MAX_CONTENT_CHARS, required=True)
        if contains_secret_text(content_text):
            raise CognitionValidationError(
                "content appears to contain a secret value; refusing to store it"
            )
        summary_text = self._clean(summary, "summary", _MAX_SUMMARY_CHARS)
        if contains_secret_text(summary_text):
            raise CognitionValidationError("summary appears to contain a secret value")
        provenance_text = self._clean(provenance, "provenance", 500, required=True)
        if contains_secret_text(provenance_text):
            raise CognitionValidationError("provenance appears to contain a secret value")
        source_kind_value = str(source_kind or "operator").strip().lower()
        if source_kind_value not in MEMORY_SOURCE_KINDS:
            raise CognitionValidationError(f"unsupported source_kind: {source_kind_value}")
        source_id_text = self._clean(source_id, "source_id", 200)
        if not isinstance(confidence, (int, float)) or isinstance(confidence, bool):
            raise CognitionValidationError("confidence must be a number")
        confidence_value = float(confidence)
        if not 0.0 <= confidence_value <= 1.0:
            raise CognitionValidationError("confidence must be between 0 and 1")
        verification_value = str(verification or "unverified").strip().lower()
        if verification_value not in MEMORY_VERIFICATIONS:
            raise CognitionValidationError(f"unsupported verification: {verification_value}")
        dedupe_text = self._clean(dedupe_key, "dedupe_key", 200) or None
        if dedupe_text is not None and not _ID_RE.fullmatch(dedupe_text):
            raise CognitionValidationError("dedupe_key has invalid characters")
        subject_text = self._clean(subject, "subject", 500) or None
        predicate_text = self._clean(predicate, "predicate", 200) or None
        object_text = self._clean(object_value, "object_value", 2_000) or None
        for field_name, field_value in (
            ("subject", subject_text),
            ("predicate", predicate_text),
            ("object_value", object_text),
        ):
            if field_value and contains_secret_text(field_value):
                raise CognitionValidationError(f"{field_name} appears to contain a secret value")
        tags_value = normalize_tags(tags)
        metadata_value = validate_json_mapping(
            metadata or {}, field="metadata", max_bytes=_MAX_METADATA_BYTES
        )
        now = self._now()
        now_iso = now.isoformat()
        if ttl_seconds is not None:
            if expires_at is not None:
                raise CognitionValidationError("pass either ttl_seconds or expires_at, not both")
            if (
                not isinstance(ttl_seconds, (int, float))
                or isinstance(ttl_seconds, bool)
                or ttl_seconds <= 0
                or ttl_seconds > 10 * 365 * 24 * 3600
            ):
                raise CognitionValidationError(
                    "ttl_seconds must be a positive number up to 10 years"
                )
            expires_value: str | None = (now + timedelta(seconds=float(ttl_seconds))).isoformat()
        elif expires_at is not None:
            expires_value = parse_iso(expires_at, "expires_at")
            if datetime.fromisoformat(expires_value) <= now:
                raise CognitionValidationError("expires_at must be in the future")
        else:
            expires_value = None
        content_hash = _record_content_hash(
            memory_kind.value,
            content_text,
            subject_text,
            predicate_text,
            object_text,
        )
        memory_id = f"mem_{uuid.uuid4().hex[:20]}"
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                if dedupe_text is not None:
                    existing_row = db.execute(
                        "SELECT * FROM cognition_memory WHERE tenant_id=? AND "
                        "workspace_id=? AND user_id=? AND kind=? AND dedupe_key=? "
                        "AND superseded_by IS NULL AND deleted_at IS NULL",
                        (
                            *scope_values,
                            memory_kind.value,
                            dedupe_text,
                        ),
                    ).fetchone()
                    if existing_row is not None:
                        existing = self._row_to_record(existing_row)
                        expired = existing.expired_at is not None or (
                            existing.expires_at is not None
                            and datetime.fromisoformat(existing.expires_at) <= now
                        )
                        if not expired and existing.content_hash == content_hash:
                            changes: dict[str, Any] = {}
                            new_tags = tuple(dict.fromkeys((*existing.tags, *tags_value)))
                            new_verification = existing.verification
                            new_confidence = existing.confidence
                            new_provenance = existing.provenance
                            if (
                                verification_value == "verified"
                                and existing.verification != "verified"
                            ):
                                new_verification = "verified"
                                new_confidence = max(existing.confidence, confidence_value)
                                new_provenance = provenance_text
                            if new_tags != existing.tags:
                                changes["tags"] = list(new_tags)
                            if new_verification != existing.verification:
                                changes["verification"] = new_verification
                            if new_confidence != existing.confidence:
                                changes["confidence"] = new_confidence
                            if new_provenance != existing.provenance:
                                changes["provenance"] = new_provenance
                            if changes:
                                db.execute(
                                    "UPDATE cognition_memory SET tags_json=?, "
                                    "verification=?, confidence=?, provenance=?, "
                                    "revision=revision+1, updated_at=? WHERE "
                                    "tenant_id=? AND workspace_id=? AND user_id=? "
                                    "AND memory_id=?",
                                    (
                                        json.dumps(list(new_tags), ensure_ascii=False),
                                        new_verification,
                                        new_confidence,
                                        new_provenance,
                                        now_iso,
                                        *scope_values,
                                        existing.memory_id,
                                    ),
                                )
                                self._event(
                                    db,
                                    scope_values,
                                    existing.memory_id,
                                    "memory_updated",
                                    actor_kind,
                                    actor_id,
                                    {"changes": changes},
                                    now_iso,
                                )
                            updated = db.execute(
                                "SELECT * FROM cognition_memory WHERE "
                                "tenant_id=? AND workspace_id=? AND user_id=? "
                                "AND memory_id=?",
                                (*scope_values, existing.memory_id),
                            ).fetchone()
                            db.commit()
                            return self._row_to_record(updated), False
                        # Supersede expired or changed record with the same key.
                        db.execute(
                            "UPDATE cognition_memory SET superseded_by=?, "
                            "expired_at=CASE WHEN expired_at IS NULL AND ? THEN ? "
                            "ELSE expired_at END, updated_at=? WHERE tenant_id=? "
                            "AND workspace_id=? AND user_id=? AND memory_id=?",
                            (
                                memory_id,
                                1 if expired else 0,
                                now_iso if expired else None,
                                now_iso,
                                *scope_values,
                                existing.memory_id,
                            ),
                        )
                        self._event(
                            db,
                            scope_values,
                            existing.memory_id,
                            "memory_superseded",
                            actor_kind,
                            actor_id,
                            {
                                "superseded_by": memory_id,
                                "reason": "dedupe_key_reuse",
                            },
                            now_iso,
                        )
                consolidated_from: list[str] = []
                supersedes_id: str | None = None
                if dedupe_text is not None:
                    old_row = db.execute(
                        "SELECT memory_id FROM cognition_memory WHERE "
                        "tenant_id=? AND workspace_id=? AND user_id=? AND "
                        "superseded_by=? ORDER BY created_at ASC LIMIT 1",
                        (*scope_values, memory_id),
                    ).fetchone()
                    if old_row is not None:
                        supersedes_id = old_row["memory_id"]
                db.execute(
                    "INSERT INTO cognition_memory("
                    "tenant_id, workspace_id, user_id, memory_id, kind, content, "
                    "summary, provenance, source_kind, source_id, tags_json, "
                    "confidence, verification, dedupe_key, subject, predicate, "
                    "object_value, metadata_json, expires_at, expired_at, "
                    "supersedes, superseded_by, consolidated_from_json, "
                    "content_hash, revision, created_at, updated_at, deleted_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        *scope_values,
                        memory_id,
                        memory_kind.value,
                        content_text,
                        summary_text,
                        provenance_text,
                        source_kind_value,
                        source_id_text,
                        json.dumps(list(tags_value), ensure_ascii=False),
                        confidence_value,
                        verification_value,
                        dedupe_text,
                        subject_text,
                        predicate_text,
                        object_text,
                        canonical_json(metadata_value),
                        expires_value,
                        None,
                        supersedes_id,
                        None,
                        json.dumps(consolidated_from),
                        content_hash,
                        1,
                        now_iso,
                        now_iso,
                        None,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    memory_id,
                    "memory_retained",
                    actor_kind,
                    actor_id,
                    {
                        "kind": memory_kind.value,
                        "verification": verification_value,
                        "dedupe_key": dedupe_text,
                        "supersedes": supersedes_id,
                    },
                    now_iso,
                )
                row = db.execute(
                    "SELECT * FROM cognition_memory WHERE tenant_id=? AND "
                    "workspace_id=? AND user_id=? AND memory_id=?",
                    (*scope_values, memory_id),
                ).fetchone()
                db.commit()
                return self._row_to_record(row), True
            except Exception:
                db.rollback()
                raise

    def forget(
        self,
        scope: CognitionScope,
        memory_id: str,
        *,
        actor_kind: str = "operator",
        actor_id: str = "",
        reason: str = "",
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        memory_id_text = self._clean(memory_id, "memory_id", 128, required=True)
        reason_text = self._clean(reason, "reason", 1_000)
        now_iso = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM cognition_memory WHERE tenant_id=? AND "
                    "workspace_id=? AND user_id=? AND memory_id=?",
                    (*scope_values, memory_id_text),
                ).fetchone()
                if row is None:
                    raise CognitionNotFound("memory record not found")
                already_deleted = row["deleted_at"] is not None
                if not already_deleted:
                    db.execute(
                        "UPDATE cognition_memory SET deleted_at=?, updated_at=? "
                        "WHERE tenant_id=? AND workspace_id=? AND user_id=? AND "
                        "memory_id=?",
                        (now_iso, now_iso, *scope_values, memory_id_text),
                    )
                    self._event(
                        db,
                        scope_values,
                        memory_id_text,
                        "memory_forgotten",
                        actor_kind,
                        actor_id,
                        {"reason": reason_text},
                        now_iso,
                    )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return {
            "forgotten": True,
            "memory_id": memory_id_text,
            "already_deleted": already_deleted,
            "removes_from_memory": True,
            "removes_from_trained_weights": False,
            "note": (
                "record tombstoned; deleting a record is not neural unlearning "
                "and does not remove influence from trained weights"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    def get(
        self,
        scope: CognitionScope,
        memory_id: str,
        *,
        include_deleted: bool = True,
    ) -> CognitiveMemoryRecord | None:
        scope_values = self._scope(scope)
        memory_id_text = self._clean(memory_id, "memory_id", 128, required=True)
        with self._lock:
            db = self._connect()
            row = db.execute(
                "SELECT * FROM cognition_memory WHERE tenant_id=? AND "
                "workspace_id=? AND user_id=? AND memory_id=?",
                (*scope_values, memory_id_text),
            ).fetchone()
        if row is None:
            return None
        record = self._row_to_record(row)
        if not include_deleted and record.deleted_at is not None:
            return None
        return record

    @staticmethod
    def _active_sql(alias: str = "") -> str:
        prefix = f"{alias}." if alias else ""
        return (
            f"{prefix}deleted_at IS NULL AND {prefix}superseded_by IS NULL "
            f"AND {prefix}expired_at IS NULL"
        )

    def list_records(
        self,
        scope: CognitionScope,
        *,
        kind: str | MemoryKind | None = None,
        verification: str | None = None,
        tag: str | None = None,
        include_deleted: bool = False,
        include_superseded: bool = False,
        include_expired: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[CognitiveMemoryRecord], int]:
        scope_values = self._scope(scope)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise CognitionValidationError("limit must be between 1 and 200")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise CognitionValidationError("offset must be a non-negative integer")
        clauses = [
            "tenant_id=?",
            "workspace_id=?",
            "user_id=?",
        ]
        params: list[Any] = list(scope_values)
        if kind is not None:
            clauses.append("kind=?")
            params.append(self._kind(kind).value)
        if verification is not None:
            value = str(verification).strip().lower()
            if value not in MEMORY_VERIFICATIONS:
                raise CognitionValidationError(f"unsupported verification: {verification}")
            clauses.append("verification=?")
            params.append(value)
        if tag is not None:
            tag_text = self._clean(tag, "tag", _MAX_TAG_CHARS, required=True).lower()
            clauses.append(
                "EXISTS (SELECT 1 FROM json_each(cognition_memory.tags_json) "
                "AS tag_entry WHERE tag_entry.value = ?)"
            )
            params.append(tag_text)
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        if not include_superseded:
            clauses.append("superseded_by IS NULL")
        now_iso = self._now_iso()
        if not include_expired:
            clauses.append("expired_at IS NULL")
            clauses.append("(expires_at IS NULL OR expires_at > ?)")
            params.append(now_iso)
        where = " AND ".join(clauses)
        with self._lock:
            db = self._connect()
            total = int(
                db.execute(
                    # Only fixed predicates are joined. All values are bound.
                    f"SELECT COUNT(*) FROM cognition_memory WHERE {where}",  # nosec B608
                    params,
                ).fetchone()[0]
            )
            rows = db.execute(
                # Only fixed predicates are joined. All values are bound.
                f"SELECT * FROM cognition_memory WHERE {where} "  # nosec B608
                "ORDER BY updated_at DESC, memory_id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        records = []
        for row in rows:
            record = self._row_to_record(row)
            if (
                not include_expired
                and record.expires_at is not None
                and record.expires_at <= now_iso
            ):
                continue
            records.append(record)
        return records, total

    def recall(
        self,
        scope: CognitionScope,
        query: str = "",
        *,
        kinds: Sequence[str | MemoryKind] | None = None,
        tags: Iterable[str] | None = None,
        verification: str | None = None,
        limit: int = 20,
    ) -> list[CognitiveMemoryRecord]:
        scope_values = self._scope(scope)
        query_text = self._clean(query, "query", _MAX_RECALL_QUERY)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise CognitionValidationError("limit must be between 1 and 100")
        clauses = [
            "tenant_id=?",
            "workspace_id=?",
            "user_id=?",
            "deleted_at IS NULL",
            "superseded_by IS NULL",
            "expired_at IS NULL",
        ]
        params: list[Any] = list(scope_values)
        if kinds:
            kind_values = [self._kind(item).value for item in kinds]
            clauses.append(f"kind IN ({','.join('?' for _ in kind_values)})")
            params.extend(kind_values)
        if verification is not None:
            value = str(verification).strip().lower()
            if value not in MEMORY_VERIFICATIONS:
                raise CognitionValidationError(f"unsupported verification: {verification}")
            clauses.append("verification=?")
            params.append(value)
        now_iso = self._now_iso()
        query_tokens = _tokens(query_text)
        tags_filter = set(normalize_tags(tags)) if tags is not None else set()
        with self._lock:
            db = self._connect()
            rows = db.execute(
                # Predicates and question marks only. Values are bound.
                "SELECT * FROM cognition_memory WHERE "  # nosec B608
                + " AND ".join(clauses)
                + " ORDER BY updated_at DESC, memory_id DESC",
                params,
            ).fetchall()
        candidates: list[tuple[float, CognitiveMemoryRecord]] = []
        for row in rows:
            record = self._row_to_record(row)
            if record.expires_at is not None and record.expires_at <= now_iso:
                continue
            if tags_filter and not tags_filter.issubset(set(record.tags)):
                continue
            if not query_tokens:
                candidates.append((0.0, record))
                continue
            document = " ".join(
                part
                for part in (
                    record.content,
                    record.summary,
                    " ".join(record.tags),
                    record.subject or "",
                    record.predicate or "",
                    record.object_value or "",
                )
                if part
            )
            overlap = len(query_tokens & _tokens(document))
            if overlap == 0:
                continue
            score = (
                overlap / len(query_tokens)
                + 0.05 * min(overlap, 3)
                + 0.05 * record.confidence
                + (0.1 if record.verification == "verified" else 0.0)
            )
            candidates.append((score, record))
        candidates.sort(key=lambda item: (item[0], item[1].updated_at), reverse=True)
        return [record for _, record in candidates[:limit]]

    def context_pack(
        self,
        scope: CognitionScope,
        query: str = "",
        *,
        max_chars: int = 1200,
        kinds: Sequence[str | MemoryKind] | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Lossy bounded context pack for prompts; originals stay unchanged."""
        if not isinstance(max_chars, int) or isinstance(max_chars, bool):
            raise CognitionValidationError("max_chars must be an integer")
        if not 64 <= max_chars <= 50_000:
            raise CognitionValidationError("max_chars must be between 64 and 50000")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise CognitionValidationError("limit must be between 1 and 100")
        query_text = self._clean(query, "query", _MAX_RECALL_QUERY)
        records = self.recall(
            scope,
            query_text,
            kinds=kinds,
            limit=limit,
        )
        original_chars = sum(
            len(record.summary.strip() or record.content.strip()) for record in records
        )
        if not records:
            return {
                "query": query_text,
                "packed": "",
                "citations": [],
                "included": 0,
                "dropped": 0,
                "original_chars": 0,
                "packed_chars": 0,
                "max_chars": max_chars,
                "compression_ratio": 0.0,
                "note": "no active memory matched; no state was changed",
                "protocol_version": PROTOCOL_VERSION,
            }
        lines: list[str] = []
        citations: list[str] = []
        used = 0
        dropped = 0
        for record in records:
            header = f"[{record.kind.value}|{record.verification}|" f"{record.memory_id}] "
            source_text = record.summary.strip() or record.content.strip()
            compact = " ".join(source_text.split())
            budget = max_chars - used - len(header) - (1 if lines else 0)
            if budget < 24:
                dropped += 1
                continue
            if len(compact) > budget:
                snippet = compact[: max(0, budget - 1)].rstrip() + "…"
            else:
                snippet = compact
            line = header + snippet
            lines.append(line)
            citations.append(record.memory_id)
            used += len(line) + (1 if len(lines) > 1 else 0)
        packed = "\n".join(lines)
        return {
            "query": query_text,
            "packed": packed,
            "citations": citations,
            "included": len(citations),
            "dropped": dropped + max(0, len(records) - len(citations) - dropped),
            "original_chars": original_chars,
            "packed_chars": len(packed),
            "max_chars": max_chars,
            "compression_ratio": round(original_chars / max(1, len(packed)), 2),
            "note": (
                "bounded lossy context pack; originals remain in the store and "
                "no record was modified"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }

    def list_events(
        self,
        scope: CognitionScope,
        *,
        memory_id: str | None = None,
        limit: int = 100,
        after: int = 0,
    ) -> list[dict[str, Any]]:
        scope_values = self._scope(scope)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise CognitionValidationError("limit must be between 1 and 500")
        if not isinstance(after, int) or isinstance(after, bool) or after < 0:
            raise CognitionValidationError("after must be a non-negative integer")
        clauses = [
            "tenant_id=?",
            "workspace_id=?",
            "user_id=?",
            "event_id>?",
        ]
        params: list[Any] = [*scope_values, after]
        if memory_id is not None:
            clauses.append("memory_id=?")
            params.append(self._clean(memory_id, "memory_id", 128, required=True))
        with self._lock:
            db = self._connect()
            rows = db.execute(
                # Only fixed predicates are joined. All values are bound.
                "SELECT * FROM cognition_memory_events WHERE "  # nosec B608
                + " AND ".join(clauses)
                + " ORDER BY event_id ASC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "memory_id": row["memory_id"],
                "event_type": row["event_type"],
                "actor_kind": row["actor_kind"],
                "actor_id": row["actor_id"],
                "data": dict(json.loads(row["data_json"] or "{}")),
                "created_at": row["created_at"],
                "protocol_version": PROTOCOL_VERSION,
            }
            for row in rows
        ]

    def list_conflicts(
        self,
        scope: CognitionScope,
        *,
        status: str | None = "open",
        limit: int = 100,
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
            if status_value not in {"open", "resolved", "dismissed"}:
                raise CognitionValidationError(f"unsupported conflict status: {status}")
            clauses.append("status=?")
            params.append(status_value)
        where = " AND ".join(clauses)
        with self._lock:
            db = self._connect()
            total = int(
                db.execute(
                    # Only fixed predicates are joined. All values are bound.
                    f"SELECT COUNT(*) FROM cognition_memory_conflicts WHERE {where}",  # nosec B608
                    params,
                ).fetchone()[0]
            )
            rows = db.execute(
                # Only fixed predicates are joined. All values are bound.
                f"SELECT * FROM cognition_memory_conflicts WHERE {where} "  # nosec B608
                "ORDER BY updated_at DESC, conflict_id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [self._row_to_conflict(row) for row in rows], total

    # ------------------------------------------------------------------
    # Consolidation & contradiction handling
    # ------------------------------------------------------------------
    def consolidate(
        self,
        scope: CognitionScope,
        *,
        actor_kind: str = "system",
        actor_id: str = "consolidation",
        promote: bool = False,
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        now = self._now()
        now_iso = now.isoformat()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                expired_count = 0
                expired_ids: list[str] = []
                rows = db.execute(
                    "SELECT * FROM cognition_memory WHERE tenant_id=? AND "
                    "workspace_id=? AND user_id=? AND deleted_at IS NULL AND "
                    "superseded_by IS NULL AND expired_at IS NULL",
                    scope_values,
                ).fetchall()
                for row in rows:
                    if row["expires_at"] is not None and row["expires_at"] <= now_iso:
                        db.execute(
                            "UPDATE cognition_memory SET expired_at=?, updated_at=? "
                            "WHERE tenant_id=? AND workspace_id=? AND user_id=? "
                            "AND memory_id=?",
                            (now_iso, now_iso, *scope_values, row["memory_id"]),
                        )
                        expired_count += 1
                        expired_ids.append(row["memory_id"])

                active_rows = db.execute(
                    "SELECT * FROM cognition_memory WHERE tenant_id=? AND "
                    "workspace_id=? AND user_id=? AND deleted_at IS NULL AND "
                    "superseded_by IS NULL AND expired_at IS NULL",
                    scope_values,
                ).fetchall()
                active = [self._row_to_record(row) for row in active_rows]
                by_hash: dict[tuple[str, str], list[CognitiveMemoryRecord]] = {}
                for record in active:
                    by_hash.setdefault((record.kind.value, record.content_hash), []).append(record)
                duplicates_merged = 0
                superseded_ids: list[str] = []
                for group in by_hash.values():
                    if len(group) < 2:
                        continue
                    group.sort(
                        key=lambda item: (
                            0 if item.verification == "verified" else 1,
                            -item.confidence,
                            item.created_at,
                            item.memory_id,
                        )
                    )
                    keeper = group[0]
                    losers = group[1:]
                    merged_sources = list(keeper.consolidated_from)
                    for loser in losers:
                        merged_sources.append(loser.memory_id)
                        merged_sources.extend(loser.consolidated_from)
                        db.execute(
                            "UPDATE cognition_memory SET superseded_by=?, "
                            "updated_at=? WHERE tenant_id=? AND workspace_id=? "
                            "AND user_id=? AND memory_id=?",
                            (
                                keeper.memory_id,
                                now_iso,
                                *scope_values,
                                loser.memory_id,
                            ),
                        )
                        self._event(
                            db,
                            scope_values,
                            loser.memory_id,
                            "memory_superseded",
                            actor_kind,
                            actor_id,
                            {
                                "superseded_by": keeper.memory_id,
                                "reason": "duplicate_consolidation",
                            },
                            now_iso,
                        )
                        duplicates_merged += 1
                        superseded_ids.append(loser.memory_id)
                    deduped_sources = list(dict.fromkeys(merged_sources))
                    db.execute(
                        "UPDATE cognition_memory SET consolidated_from_json=?, "
                        "revision=revision+1, updated_at=? WHERE tenant_id=? AND "
                        "workspace_id=? AND user_id=? AND memory_id=?",
                        (
                            json.dumps(deduped_sources),
                            now_iso,
                            *scope_values,
                            keeper.memory_id,
                        ),
                    )

                superseded_set = set(superseded_ids)
                active = [record for record in active if record.memory_id not in superseded_set]

                # Contradiction detection on structured semantic claims.
                semantic_groups: dict[tuple[str, str], list[CognitiveMemoryRecord]] = {}
                for record in active:
                    if record.kind is not MemoryKind.SEMANTIC:
                        continue
                    if record.verification == "rejected":
                        continue
                    if not (record.subject and record.predicate and record.object_value):
                        continue
                    key = (
                        normalize_ws(record.subject).lower(),
                        normalize_ws(record.predicate).lower(),
                    )
                    semantic_groups.setdefault(key, []).append(record)
                conflicts_detected = 0
                conflicts_new = 0
                conflicts_updated = 0
                for (subject_norm, predicate_norm), group in semantic_groups.items():
                    objects = {normalize_ws(item.object_value or "").lower() for item in group}
                    if len(objects) <= 1:
                        continue
                    conflicts_detected += 1
                    ordered = sorted(group, key=lambda item: item.memory_id)
                    candidates = [
                        {
                            "memory_id": item.memory_id,
                            "object_value": item.object_value,
                            "confidence": item.confidence,
                            "verification": item.verification,
                            "provenance": item.provenance,
                        }
                        for item in ordered
                    ]
                    conflict_key = sha256_text(f"{subject_norm}\x00{predicate_norm}")[:32]
                    candidates_json = canonical_json(candidates)
                    existing_conflict = db.execute(
                        "SELECT * FROM cognition_memory_conflicts WHERE "
                        "tenant_id=? AND workspace_id=? AND user_id=? AND "
                        "conflict_key=? AND status='open'",
                        (*scope_values, conflict_key),
                    ).fetchone()
                    if existing_conflict is not None:
                        if existing_conflict["candidates_json"] != candidates_json:
                            db.execute(
                                "UPDATE cognition_memory_conflicts SET "
                                "candidates_json=?, updated_at=? WHERE "
                                "tenant_id=? AND workspace_id=? AND user_id=? "
                                "AND conflict_id=?",
                                (
                                    candidates_json,
                                    now_iso,
                                    *scope_values,
                                    existing_conflict["conflict_id"],
                                ),
                            )
                            conflicts_updated += 1
                    else:
                        conflict_id = f"cf_{uuid.uuid4().hex[:16]}"
                        db.execute(
                            "INSERT INTO cognition_memory_conflicts("
                            "tenant_id, workspace_id, user_id, conflict_id, "
                            "conflict_key, subject, predicate, candidates_json, "
                            "status, resolution_json, created_at, updated_at"
                            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                *scope_values,
                                conflict_id,
                                conflict_key,
                                subject_norm,
                                predicate_norm,
                                candidates_json,
                                "open",
                                "{}",
                                now_iso,
                                now_iso,
                            ),
                        )
                        self._event(
                            db,
                            scope_values,
                            None,
                            "conflict_detected",
                            actor_kind,
                            actor_id,
                            {
                                "conflict_id": conflict_id,
                                "subject": subject_norm,
                                "predicate": predicate_norm,
                                "candidates": [item["memory_id"] for item in candidates],
                            },
                            now_iso,
                        )
                        conflicts_new += 1

                # Verified episodic -> semantic/procedural promotion candidates.
                promotion_candidates: list[dict[str, Any]] = []
                promoted_ids: list[str] = []
                for record in active:
                    if record.kind is not MemoryKind.EPISODIC:
                        continue
                    if record.verification != "verified":
                        continue
                    suggested = str(record.metadata.get("promote_to") or "").strip()
                    if suggested not in {"semantic", "procedural"}:
                        continue
                    candidate = {
                        "memory_id": record.memory_id,
                        "suggested_kind": suggested,
                        "reason": ("verified episodic record with explicit promote_to"),
                    }
                    promotion_candidates.append(candidate)
                    if not promote:
                        continue
                    target_kind = MemoryKind(suggested)
                    promotion_key = f"consolidated:{record.memory_id}"
                    already = db.execute(
                        "SELECT memory_id FROM cognition_memory WHERE "
                        "tenant_id=? AND workspace_id=? AND user_id=? AND "
                        "kind=? AND dedupe_key=? AND superseded_by IS NULL AND "
                        "deleted_at IS NULL",
                        (*scope_values, target_kind.value, promotion_key),
                    ).fetchone()
                    if already is not None:
                        continue
                    new_id = f"mem_{uuid.uuid4().hex[:20]}"
                    promotion_metadata = {
                        "promoted_from": record.memory_id,
                        "promotion_reason": "verified_episodic",
                    }
                    db.execute(
                        "INSERT INTO cognition_memory("
                        "tenant_id, workspace_id, user_id, memory_id, kind, "
                        "content, summary, provenance, source_kind, source_id, "
                        "tags_json, confidence, verification, dedupe_key, "
                        "subject, predicate, object_value, metadata_json, "
                        "expires_at, expired_at, supersedes, superseded_by, "
                        "consolidated_from_json, content_hash, revision, "
                        "created_at, updated_at, deleted_at"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            *scope_values,
                            new_id,
                            target_kind.value,
                            record.content,
                            record.summary,
                            "consolidation_from_verified_episodic",
                            "consolidation",
                            actor_id or "consolidation",
                            json.dumps(list(record.tags), ensure_ascii=False),
                            record.confidence,
                            "verified",
                            promotion_key,
                            record.subject,
                            record.predicate,
                            record.object_value,
                            canonical_json(promotion_metadata),
                            None,
                            None,
                            None,
                            None,
                            json.dumps([record.memory_id]),
                            _record_content_hash(
                                target_kind.value,
                                record.content,
                                record.subject,
                                record.predicate,
                                record.object_value,
                            ),
                            1,
                            now_iso,
                            now_iso,
                            None,
                        ),
                    )
                    self._event(
                        db,
                        scope_values,
                        new_id,
                        "memory_promoted",
                        actor_kind,
                        actor_id,
                        {
                            "source_memory_id": record.memory_id,
                            "kind": target_kind.value,
                        },
                        now_iso,
                    )
                    promoted_ids.append(new_id)

                open_conflicts = int(
                    db.execute(
                        "SELECT COUNT(*) FROM cognition_memory_conflicts WHERE "
                        "tenant_id=? AND workspace_id=? AND user_id=? AND "
                        "status='open'",
                        scope_values,
                    ).fetchone()[0]
                )
                summary = {
                    "expired": expired_count,
                    "duplicates_merged": duplicates_merged,
                    "conflicts_detected": conflicts_detected,
                    "conflicts_new": conflicts_new,
                    "conflicts_updated": conflicts_updated,
                    "open_conflicts": open_conflicts,
                    "promoted": len(promoted_ids),
                    "promotion_candidates": len(promotion_candidates),
                    "changes_weights": False,
                    "promotion_granted_to_model": False,
                }
                self._event(
                    db,
                    scope_values,
                    None,
                    "memory_consolidated",
                    actor_kind,
                    actor_id,
                    summary,
                    now_iso,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return {
            "scope": scope.to_dict(),
            "consolidated_at": now_iso,
            "expired": expired_count,
            "expired_memory_ids": expired_ids,
            "duplicates_merged": duplicates_merged,
            "superseded_memory_ids": superseded_ids,
            "conflicts_detected": conflicts_detected,
            "conflicts_new": conflicts_new,
            "conflicts_updated": conflicts_updated,
            "open_conflicts": open_conflicts,
            "promotion_candidates": promotion_candidates,
            "promoted": len(promoted_ids),
            "promoted_memory_ids": promoted_ids,
            "changes_weights": False,
            "promotion_granted": False,
            "note": (
                "memory consolidation only; no model training, activation or "
                "capability grant occurs"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }

    def resolve_conflict(
        self,
        scope: CognitionScope,
        conflict_id: str,
        *,
        winner_memory_id: str | None = None,
        note: str = "",
        verify_winner: bool = False,
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        conflict_id_text = self._clean(conflict_id, "conflict_id", 128, required=True)
        note_text = self._clean(note, "note", 2_000)
        now_iso = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM cognition_memory_conflicts WHERE "
                    "tenant_id=? AND workspace_id=? AND user_id=? AND "
                    "conflict_id=?",
                    (*scope_values, conflict_id_text),
                ).fetchone()
                if row is None:
                    raise CognitionNotFound("memory conflict not found")
                if row["status"] != "open":
                    raise CognitionConflict(f"memory conflict is already {row['status']}")
                candidates = list(json.loads(row["candidates_json"] or "[]"))
                candidate_ids = [item.get("memory_id") for item in candidates]
                superseded_losers: list[str] = []
                if winner_memory_id is not None:
                    winner_id = self._clean(
                        winner_memory_id,
                        "winner_memory_id",
                        128,
                        required=True,
                    )
                    if winner_id not in candidate_ids:
                        raise CognitionValidationError(
                            "winner_memory_id is not a candidate of this conflict"
                        )
                    winner_row = db.execute(
                        "SELECT * FROM cognition_memory WHERE tenant_id=? AND "
                        "workspace_id=? AND user_id=? AND memory_id=?",
                        (*scope_values, winner_id),
                    ).fetchone()
                    if winner_row is None or winner_row["deleted_at"] is not None:
                        raise CognitionConflict("winner memory record is unavailable")
                    for loser_id in candidate_ids:
                        if not loser_id or loser_id == winner_id:
                            continue
                        loser_row = db.execute(
                            "SELECT * FROM cognition_memory WHERE tenant_id=? "
                            "AND workspace_id=? AND user_id=? AND memory_id=?",
                            (*scope_values, loser_id),
                        ).fetchone()
                        if (
                            loser_row is None
                            or loser_row["deleted_at"] is not None
                            or loser_row["superseded_by"] is not None
                        ):
                            continue
                        db.execute(
                            "UPDATE cognition_memory SET superseded_by=?, "
                            "updated_at=? WHERE tenant_id=? AND workspace_id=? "
                            "AND user_id=? AND memory_id=?",
                            (
                                winner_id,
                                now_iso,
                                *scope_values,
                                loser_id,
                            ),
                        )
                        self._event(
                            db,
                            scope_values,
                            loser_id,
                            "memory_superseded",
                            actor_kind,
                            actor_id,
                            {
                                "superseded_by": winner_id,
                                "reason": "conflict_resolved",
                                "conflict_id": conflict_id_text,
                            },
                            now_iso,
                        )
                        superseded_losers.append(loser_id)
                    if verify_winner:
                        db.execute(
                            "UPDATE cognition_memory SET verification='verified', "
                            "revision=revision+1, updated_at=? WHERE tenant_id=? "
                            "AND workspace_id=? AND user_id=? AND memory_id=?",
                            (now_iso, *scope_values, winner_id),
                        )
                resolution = {
                    "winner_memory_id": winner_memory_id,
                    "note": note_text,
                    "resolved_by": actor_id,
                    "resolved_at": now_iso,
                    "superseded_memory_ids": superseded_losers,
                    "verify_winner": bool(verify_winner and winner_memory_id),
                }
                status = "resolved" if winner_memory_id is not None else "dismissed"
                db.execute(
                    "UPDATE cognition_memory_conflicts SET status=?, "
                    "resolution_json=?, updated_at=? WHERE tenant_id=? AND "
                    "workspace_id=? AND user_id=? AND conflict_id=?",
                    (
                        status,
                        canonical_json(resolution),
                        now_iso,
                        *scope_values,
                        conflict_id_text,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    winner_memory_id,
                    "conflict_resolved",
                    actor_kind,
                    actor_id,
                    {
                        "conflict_id": conflict_id_text,
                        "status": status,
                        "winner_memory_id": winner_memory_id,
                        "superseded_memory_ids": superseded_losers,
                    },
                    now_iso,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return {
            "resolved": True,
            "conflict_id": conflict_id_text,
            "status": status,
            "winner_memory_id": winner_memory_id,
            "superseded_memory_ids": superseded_losers,
            "resolution": resolution,
            "protocol_version": PROTOCOL_VERSION,
        }


__all__ = ["CognitiveMemoryStore", "PROTOCOL_VERSION"]
