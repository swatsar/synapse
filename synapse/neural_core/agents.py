"""Durable declarative agent profiles for the experimental own core.

Profiles describe roles, requested capabilities and bounded configuration for
core-managed agents. They never spawn a process, grant capabilities or activate
a model: creation, lifecycle management and controlled profile replication are
performed only through gated ``InvocationService`` actions.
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

from synapse.cognition.models import CognitionScope, CognitionValidationError
from synapse.cognition.validation import (
    canonical_json,
    clean_text,
    sha256_text,
    validate_json_mapping,
)

PROTOCOL_VERSION = "1.0"
_MAX_NAME_CHARS = 120
_MAX_ROLE_CHARS = 64
_MAX_DESCRIPTION_CHARS = 2_000
_MAX_CONFIG_BYTES = 32 * 1024
_MAX_METADATA_BYTES = 32 * 1024
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_:.-]{1,80}$")
_STATUS_VALUES = frozenset({"active", "disabled", "archived"})


class CoreAgentStore:
    """SQLite WAL ledger of scoped, declarative core agent profiles."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._db: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    def _now_iso(self) -> str:
        return datetime.now(UTC).isoformat()

    def _exists(self) -> bool:
        return self.db_path == ":memory:" or Path(self.db_path).is_file()

    def _connect(self) -> sqlite3.Connection:
        if self._db is None:
            if self.db_path != ":memory:":
                Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA busy_timeout=30000")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS core_agents(
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    role TEXT NOT NULL,
                    description TEXT NOT NULL,
                    allowed_capabilities_json TEXT NOT NULL,
                    config_json TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    replicated_from TEXT,
                    content_hash TEXT NOT NULL,
                    created_by_kind TEXT NOT NULL,
                    created_by_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, workspace_id, user_id, agent_id)
                );
                CREATE INDEX IF NOT EXISTS idx_core_agents_scope
                    ON core_agents(tenant_id, workspace_id, user_id, status, updated_at DESC);
                CREATE TABLE IF NOT EXISTS core_agent_events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor_kind TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """)
            self._db.commit()
        return self._db

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def _scope(self, scope: CognitionScope) -> tuple[str, str, str]:
        if not isinstance(scope, CognitionScope):
            raise CognitionValidationError("scope is required")
        return (
            clean_text(scope.tenant_id, "tenant_id", 128, required=True),
            clean_text(scope.workspace_id, "workspace_id", 1024, required=True),
            clean_text(scope.user_id, "user_id", 256, required=True),
        )

    @staticmethod
    def _row_agent(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "agent_id": row["agent_id"],
            "name": row["name"],
            "role": row["role"],
            "description": row["description"],
            "allowed_capabilities": list(json.loads(row["allowed_capabilities_json"] or "[]")),
            "config": dict(json.loads(row["config_json"] or "{}")),
            "metadata": dict(json.loads(row["metadata_json"] or "{}")),
            "status": row["status"],
            "generation": int(row["generation"]),
            "replicated_from": row["replicated_from"],
            "content_hash": row["content_hash"],
            "created_by_kind": row["created_by_kind"],
            "created_by_id": row["created_by_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "protocol_version": PROTOCOL_VERSION,
        }

    @staticmethod
    def _event(
        db: sqlite3.Connection,
        scope: tuple[str, str, str],
        agent_id: str,
        event_type: str,
        actor_kind: str,
        actor_id: str,
        data: Mapping[str, Any],
        created_at: str,
    ) -> None:
        db.execute(
            "INSERT INTO core_agent_events("
            "tenant_id, workspace_id, user_id, agent_id, event_type, "
            "actor_kind, actor_id, data_json, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (
                *scope,
                agent_id,
                event_type,
                actor_kind,
                actor_id,
                canonical_json(dict(data)),
                created_at,
            ),
        )

    def _fetch(
        self, db: sqlite3.Connection, scope: tuple[str, str, str], agent_id: str
    ) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM core_agents WHERE tenant_id=? AND workspace_id=? "
            "AND user_id=? AND agent_id=?",
            (*scope, agent_id),
        ).fetchone()

    def create_agent(
        self,
        scope: CognitionScope,
        *,
        name: str,
        role: str,
        description: str = "",
        allowed_capabilities: Sequence[str] | None = None,
        config: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        created_by_kind: str = "principal",
        created_by_id: str = "",
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        name_text = clean_text(name, "name", _MAX_NAME_CHARS, required=True)
        role_text = clean_text(role, "role", _MAX_ROLE_CHARS, required=True)
        description_text = clean_text(description, "description", _MAX_DESCRIPTION_CHARS)
        raw_caps = allowed_capabilities or ()
        if isinstance(raw_caps, (str, bytes)) or not isinstance(raw_caps, (list, tuple)):
            raise CognitionValidationError("allowed_capabilities must be a list")
        caps: list[str] = []
        for item in raw_caps:
            capability = clean_text(item, "allowed_capabilities", 80, required=True)
            if not _CAPABILITY_RE.fullmatch(capability):
                raise CognitionValidationError("invalid capability name")
            if capability not in caps:
                caps.append(capability)
        if not caps or len(caps) > 16:
            raise CognitionValidationError("allowed_capabilities must contain 1..16 items")
        config_value = validate_json_mapping(
            config or {}, field="config", max_bytes=_MAX_CONFIG_BYTES
        )
        metadata_value = validate_json_mapping(
            metadata or {}, field="metadata", max_bytes=_MAX_METADATA_BYTES
        )
        now_iso = self._now_iso()
        agent_id = f"ca_{uuid.uuid4().hex[:16]}"
        actor_kind = clean_text(created_by_kind, "created_by_kind", 32, required=True)
        actor_id = clean_text(created_by_id, "created_by_id", 200)
        core = {
            "name": name_text,
            "role": role_text,
            "description": description_text,
            "allowed_capabilities": caps,
            "config": config_value,
            "metadata": metadata_value,
        }
        content_hash = sha256_text(canonical_json(core))
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "INSERT INTO core_agents("
                    "tenant_id, workspace_id, user_id, agent_id, name, role, "
                    "description, allowed_capabilities_json, config_json, "
                    "metadata_json, status, generation, replicated_from, "
                    "content_hash, created_by_kind, created_by_id, created_at, updated_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        *scope_values,
                        agent_id,
                        name_text,
                        role_text,
                        description_text,
                        canonical_json(caps),
                        canonical_json(config_value),
                        canonical_json(metadata_value),
                        "active",
                        0,
                        None,
                        content_hash,
                        actor_kind,
                        actor_id,
                        now_iso,
                        now_iso,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    agent_id,
                    "agent_created",
                    actor_kind,
                    actor_id,
                    {"role": role_text, "content_hash": content_hash},
                    now_iso,
                )
                row = self._fetch(db, scope_values, agent_id)
                db.commit()
            except Exception:
                db.rollback()
                raise
        assert row is not None
        return self._row_agent(row)

    def get_agent(self, scope: CognitionScope, agent_id: str) -> dict[str, Any] | None:
        scope_values = self._scope(scope)
        agent_text = clean_text(agent_id, "agent_id", 64, required=True)
        if not _AGENT_ID_RE.fullmatch(agent_text):
            raise CognitionValidationError("invalid agent_id")
        if not self._exists():
            return None
        with self._lock:
            db = self._connect()
            row = self._fetch(db, scope_values, agent_text)
        return self._row_agent(row) if row is not None else None

    def list_agents(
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
        if status is not None and status not in _STATUS_VALUES:
            raise CognitionValidationError(f"unsupported agent status: {status}")
        if not self._exists():
            return [], 0
        clauses = ["tenant_id=?", "workspace_id=?", "user_id=?"]
        params: list[Any] = list(scope_values)
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        where = " AND ".join(clauses)
        with self._lock:
            db = self._connect()
            total = int(
                # Only fixed predicates are joined. All values are bound.
                db.execute(
                    f"SELECT COUNT(*) FROM core_agents WHERE {where}",  # nosec B608
                    params,
                ).fetchone()[0]
            )
            rows = db.execute(
                # Only fixed predicates are joined. All values are bound.
                f"SELECT * FROM core_agents WHERE {where} "  # nosec B608
                "ORDER BY updated_at DESC, agent_id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [self._row_agent(row) for row in rows], total

    def list_events(
        self,
        scope: CognitionScope,
        *,
        agent_id: str | None = None,
        after: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        scope_values = self._scope(scope)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise CognitionValidationError("limit must be between 1 and 200")
        if not isinstance(after, int) or isinstance(after, bool) or after < 0:
            raise CognitionValidationError("after must be a non-negative integer")
        if not self._exists():
            return []
        clauses = [
            "tenant_id=?",
            "workspace_id=?",
            "user_id=?",
            "event_id>?",
        ]
        params: list[Any] = [*scope_values, after]
        if agent_id is not None:
            agent_text = clean_text(agent_id, "agent_id", 64, required=True)
            if not _AGENT_ID_RE.fullmatch(agent_text):
                raise CognitionValidationError("invalid agent_id")
            clauses.append("agent_id=?")
            params.append(agent_text)
        with self._lock:
            db = self._connect()
            rows = db.execute(
                # Only fixed predicates are joined. All values are bound.
                "SELECT * FROM core_agent_events WHERE "  # nosec B608
                + " AND ".join(clauses)
                + " ORDER BY event_id ASC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "agent_id": row["agent_id"],
                "event_type": row["event_type"],
                "actor_kind": row["actor_kind"],
                "actor_id": row["actor_id"],
                "data": dict(json.loads(row["data_json"] or "{}")),
                "created_at": row["created_at"],
                "protocol_version": PROTOCOL_VERSION,
            }
            for row in rows
        ]

    def manage_agent(
        self,
        scope: CognitionScope,
        agent_id: str,
        action: str,
        *,
        note: str = "",
        actor_kind: str = "principal",
        actor_id: str = "",
    ) -> dict[str, Any]:
        scope_values = self._scope(scope)
        agent_text = clean_text(agent_id, "agent_id", 64, required=True)
        if not _AGENT_ID_RE.fullmatch(agent_text):
            raise CognitionValidationError("invalid agent_id")
        action_value = str(action or "").strip().lower()
        targets = {"enable": "active", "disable": "disabled", "archive": "archived"}
        if action_value not in targets:
            raise CognitionValidationError(f"unsupported agent action: {action}")
        note_text = clean_text(note, "note", 2_000)
        actor_kind_text = clean_text(actor_kind, "actor_kind", 32, required=True)
        actor_id_text = clean_text(actor_id, "actor_id", 200)
        now_iso = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch(db, scope_values, agent_text)
                if row is None:
                    raise CognitionValidationError("core agent not found")
                target = targets[action_value]
                if row["status"] == target:
                    db.commit()
                    return self._row_agent(row)
                db.execute(
                    "UPDATE core_agents SET status=?, updated_at=? WHERE "
                    "tenant_id=? AND workspace_id=? AND user_id=? AND agent_id=?",
                    (target, now_iso, *scope_values, agent_text),
                )
                self._event(
                    db,
                    scope_values,
                    agent_text,
                    f"agent_{action_value}d" if action_value != "archive" else "agent_archived",
                    actor_kind_text,
                    actor_id_text,
                    {"note": note_text, "status": target},
                    now_iso,
                )
                updated = self._fetch(db, scope_values, agent_text)
                db.commit()
            except Exception:
                db.rollback()
                raise
        assert updated is not None
        return self._row_agent(updated)

    def replicate_agent(
        self,
        scope: CognitionScope,
        agent_id: str,
        *,
        name: str | None = None,
        note: str = "",
        actor_kind: str = "principal",
        actor_id: str = "",
    ) -> dict[str, Any]:
        """Create a declarative replica of an existing core agent profile."""
        scope_values = self._scope(scope)
        agent_text = clean_text(agent_id, "agent_id", 64, required=True)
        if not _AGENT_ID_RE.fullmatch(agent_text):
            raise CognitionValidationError("invalid agent_id")
        note_text = clean_text(note, "note", 2_000)
        actor_kind_text = clean_text(actor_kind, "actor_kind", 32, required=True)
        actor_id_text = clean_text(actor_id, "actor_id", 200)
        now_iso = self._now_iso()
        new_id = f"ca_{uuid.uuid4().hex[:16]}"
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._fetch(db, scope_values, agent_text)
                if row is None:
                    raise CognitionValidationError("core agent not found")
                if row["status"] == "archived":
                    raise CognitionValidationError("archived agents cannot be replicated")
                generation = int(row["generation"]) + 1
                replica_name = (
                    clean_text(name, "name", _MAX_NAME_CHARS, required=True)
                    if name
                    else f"{row['name']} replica {generation}"[:_MAX_NAME_CHARS].strip()
                )
                core = {
                    "name": replica_name,
                    "role": row["role"],
                    "description": row["description"],
                    "allowed_capabilities": list(
                        json.loads(row["allowed_capabilities_json"] or "[]")
                    ),
                    "config": dict(json.loads(row["config_json"] or "{}")),
                    "metadata": dict(json.loads(row["metadata_json"] or "{}")),
                }
                content_hash = sha256_text(canonical_json(core))
                db.execute(
                    "INSERT INTO core_agents("
                    "tenant_id, workspace_id, user_id, agent_id, name, role, "
                    "description, allowed_capabilities_json, config_json, "
                    "metadata_json, status, generation, replicated_from, "
                    "content_hash, created_by_kind, created_by_id, created_at, updated_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        *scope_values,
                        new_id,
                        replica_name,
                        core["role"],
                        core["description"],
                        canonical_json(core["allowed_capabilities"]),
                        canonical_json(core["config"]),
                        canonical_json(core["metadata"]),
                        "active",
                        generation,
                        agent_text,
                        content_hash,
                        actor_kind_text,
                        actor_id_text,
                        now_iso,
                        now_iso,
                    ),
                )
                self._event(
                    db,
                    scope_values,
                    new_id,
                    "agent_replicated",
                    actor_kind_text,
                    actor_id_text,
                    {
                        "replicated_from": agent_text,
                        "generation": generation,
                        "note": note_text,
                        "content_hash": content_hash,
                    },
                    now_iso,
                )
                replica = self._fetch(db, scope_values, new_id)
                db.commit()
            except Exception:
                db.rollback()
                raise
        assert replica is not None
        return self._row_agent(replica)


__all__ = ["CoreAgentStore", "PROTOCOL_VERSION"]
