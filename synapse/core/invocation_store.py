"""Durable invocation ledger: idempotency and audit evidence.

Idempotency is enforced by a unique ``(principal_id, idempotency_key)`` pair.
The record is claimed *before* the executor runs, so a retry or a competing
request can never execute the same side effect twice. A process that crashes
mid-execution leaves the row in ``running``; a retry reports ``conflict``
instead of guessing that the action did not happen.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


INTERRUPTED_REASON = (
    "Execution was interrupted before a terminal result was recorded. "
    "The external outcome is unknown; manual reconciliation is required."
)


@dataclass(frozen=True)
class StoredInvocation:
    invocation_id: str
    principal_id: str
    idempotency_key: str | None
    action_key: str
    fingerprint: str
    status: str
    result_json: str | None
    error: str | None
    checkpoint_id: str | None
    task_id: str | None
    run_id: str | None
    created_at: str
    completed_at: str | None
    owner_id: str | None = None
    lease_expires_at: str | None = None
    heartbeat_at: str | None = None

    def result(self) -> dict[str, Any] | None:
        return json.loads(self.result_json) if self.result_json else None


@dataclass(frozen=True)
class ClaimResult:
    kind: str  # claimed | replay | in_progress | interrupted | mismatch
    record: StoredInvocation | None = None
    reason: str = ""
    owner_id: str | None = None


class SqliteInvocationStore:
    """SQLite-backed idempotency store with a durable audit trail."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(Path(db_path).expanduser().resolve())
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS invocations(
                    invocation_id TEXT PRIMARY KEY,
                    principal_id TEXT NOT NULL,
                    idempotency_key TEXT,
                    action_key TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    error TEXT,
                    checkpoint_id TEXT,
                    task_id TEXT,
                    run_id TEXT,
                    created_at TEXT NOT NULL,
                    completed_at TEXT,
                    owner_id TEXT,
                    lease_expires_at TEXT,
                    heartbeat_at TEXT
                );
                CREATE TABLE IF NOT EXISTS invocation_events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invocation_id TEXT NOT NULL,
                    event TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS invocation_observations(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invocation_id TEXT NOT NULL,
                    verification_status TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    observed_state_json TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    decision_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            # Older databases predate execution ownership. Add the columns in
            # place so existing rows remain readable and can be reconciled by
            # the same stale-lease sweep. This must happen before indexes that
            # reference the newer columns are created.
            columns = {
                row["name"]
                for row in db.execute("PRAGMA table_info(invocations)").fetchall()
            }
            for column in ("owner_id", "lease_expires_at", "heartbeat_at"):
                if column not in columns:
                    db.execute(f"ALTER TABLE invocations ADD COLUMN {column} TEXT")
            db.executescript(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS invocations_idempotency
                    ON invocations(principal_id, idempotency_key)
                    WHERE idempotency_key IS NOT NULL;
                CREATE INDEX IF NOT EXISTS invocations_action
                    ON invocations(action_key, created_at);
                CREATE INDEX IF NOT EXISTS invocations_status_lease
                    ON invocations(status, lease_expires_at);
                CREATE INDEX IF NOT EXISTS invocation_events_run
                    ON invocation_events(invocation_id, id);
                """
            )
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _row(row: sqlite3.Row) -> StoredInvocation:
        return StoredInvocation(
            invocation_id=row["invocation_id"],
            principal_id=row["principal_id"],
            idempotency_key=row["idempotency_key"],
            action_key=row["action_key"],
            fingerprint=row["fingerprint"],
            status=row["status"],
            result_json=row["result_json"],
            error=row["error"],
            checkpoint_id=row["checkpoint_id"],
            task_id=row["task_id"],
            run_id=row["run_id"],
            created_at=row["created_at"],
            completed_at=row["completed_at"],
            owner_id=row["owner_id"],
            lease_expires_at=row["lease_expires_at"],
            heartbeat_at=row["heartbeat_at"],
        )

    def claim(
        self,
        *,
        invocation_id: str,
        principal_id: str,
        idempotency_key: str | None,
        action_key: str,
        fingerprint: str,
        task_id: str | None = None,
        run_id: str | None = None,
        owner_id: str | None = None,
        lease_seconds: float = 60.0,
    ) -> ClaimResult:
        """Atomically claim the right to execute an idempotent action.

        A successful claim records a unique execution owner and a lease. Only
        that owner may heartbeat or finish the row. A ``running`` row whose
        lease has expired is moved to ``interrupted`` (never ``failed`` and
        never auto-retried): the process may have died after the external side
        effect happened, so the outcome is indeterminate.
        """
        created = _now()
        current = datetime.now(UTC)
        lease_expiry = _iso(current + timedelta(seconds=float(lease_seconds)))
        owner = owner_id or str(uuid.uuid4())
        with closing(self._connect()) as db:
            cursor = db.execute(
                """
                INSERT OR IGNORE INTO invocations(
                    invocation_id, principal_id, idempotency_key, action_key,
                    fingerprint, status, task_id, run_id, created_at,
                    owner_id, lease_expires_at, heartbeat_at
                ) VALUES (?,?,?,?,?,'running',?,?,?,?,?,?)
                """,
                (
                    invocation_id,
                    principal_id,
                    idempotency_key,
                    action_key,
                    fingerprint,
                    task_id,
                    run_id,
                    created,
                    owner,
                    lease_expiry,
                    created,
                ),
            )
            db.commit()
            if cursor.rowcount == 1:
                return ClaimResult("claimed", owner_id=owner)

            if idempotency_key is None:
                # Without a key the only possible collision is a duplicated
                # invocation identifier. Never match an unrelated no-key row.
                return ClaimResult("mismatch", reason="invocation id already exists")

            row = db.execute(
                "SELECT * FROM invocations WHERE principal_id=? AND idempotency_key=?",
                (principal_id, idempotency_key),
            ).fetchone()

            if row is None:
                # No key and a colliding invocation id: treat as a conflict
                # rather than silently executing with a duplicated identifier.
                return ClaimResult("mismatch", reason="invocation id already exists")

            record = self._row(row)
            if record.action_key != action_key or record.fingerprint != fingerprint:
                return ClaimResult(
                    "mismatch",
                    record=record,
                    reason="idempotency key reused with different action parameters",
                )

            if record.status == "running" and self._lease_expired(record, current):
                recovered = self._mark_interrupted(db, record, current)
                db.commit()
                return ClaimResult(
                    "interrupted" if recovered else "in_progress",
                    record=recovered or record,
                    reason=INTERRUPTED_REASON,
                )

        if record.status == "running":
            return ClaimResult(
                "in_progress",
                record=record,
                reason="an identical invocation is already running",
            )
        if record.status == "interrupted":
            return ClaimResult(
                "interrupted", record=record, reason=record.error or INTERRUPTED_REASON
            )
        return ClaimResult("replay", record=record)

    @staticmethod
    def _lease_expired(record: StoredInvocation, now: datetime) -> bool:
        """An absent lease is treated as stale (legacy crashed row)."""
        if not record.lease_expires_at:
            return True
        try:
            expiry = datetime.fromisoformat(record.lease_expires_at)
        except ValueError:
            return True
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        return expiry < now

    def _mark_interrupted(
        self,
        db: sqlite3.Connection,
        record: StoredInvocation,
        now: datetime,
    ) -> StoredInvocation | None:
        """Atomically revoke a stale owner without guessing the outcome."""
        cursor = db.execute(
            """
            UPDATE invocations
               SET status='interrupted', error=?, completed_at=?,
                   lease_expires_at=NULL
             WHERE invocation_id=? AND status='running'
               AND (lease_expires_at IS NULL OR lease_expires_at < ?)
            """,
            (INTERRUPTED_REASON, _iso(now), record.invocation_id, _iso(now)),
        )
        if cursor.rowcount != 1:
            return None
        db.execute(
            """
            INSERT INTO invocation_events(invocation_id, event, detail_json, created_at)
            VALUES (?,?,?,?)
            """,
            (
                record.invocation_id,
                "invocation_interrupted",
                json.dumps(
                    {
                        "reason": INTERRUPTED_REASON,
                        "owner_id": record.owner_id,
                        "lease_expires_at": record.lease_expires_at,
                        "heartbeat_at": record.heartbeat_at,
                        "action_key": record.action_key,
                        "reconciliation_required": True,
                    },
                    default=str,
                ),
                _iso(now),
            ),
        )
        return StoredInvocation(
            invocation_id=record.invocation_id,
            principal_id=record.principal_id,
            idempotency_key=record.idempotency_key,
            action_key=record.action_key,
            fingerprint=record.fingerprint,
            status="interrupted",
            result_json=record.result_json,
            error=INTERRUPTED_REASON,
            checkpoint_id=record.checkpoint_id,
            task_id=record.task_id,
            run_id=record.run_id,
            created_at=record.created_at,
            completed_at=_iso(now),
            owner_id=record.owner_id,
            lease_expires_at=None,
            heartbeat_at=record.heartbeat_at,
        )

    def heartbeat(
        self, invocation_id: str, owner_id: str, lease_seconds: float = 60.0
    ) -> bool:
        """Renew only the current owner's lease.

        A ``False`` result means the execution no longer owns the row (it was
        recovered, finished by another path, or the id is wrong). The caller
        must stop treating its result as authoritative.
        """
        now = datetime.now(UTC)
        expiry = _iso(now + timedelta(seconds=float(lease_seconds)))
        with closing(self._connect()) as db:
            cursor = db.execute(
                """
                UPDATE invocations
                   SET heartbeat_at=?, lease_expires_at=?
                 WHERE invocation_id=? AND owner_id=? AND status='running'
                """,
                (_iso(now), expiry, invocation_id, owner_id),
            )
            db.commit()
        return cursor.rowcount == 1

    def finish(
        self,
        invocation_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        checkpoint_id: str | None = None,
        owner_id: str | None = None,
    ) -> bool:
        """Write a terminal outcome.

        When ``owner_id`` is supplied the update is conditional on that owner
        still holding a ``running`` row. A late result from an execution whose
        lease was revoked must not overwrite the ``interrupted`` state.
        """
        with closing(self._connect()) as db:
            cursor = db.execute(
                """
                UPDATE invocations SET status=?, result_json=?, error=?,
                    checkpoint_id=?, completed_at=?, lease_expires_at=NULL
                WHERE invocation_id=? AND status='running'
                  AND (? IS NULL OR owner_id=?)
                """,
                (
                    status,
                    json.dumps(result, default=str) if result is not None else None,
                    error,
                    checkpoint_id,
                    _now(),
                    invocation_id,
                    owner_id,
                    owner_id,
                ),
            )
            db.commit()
        return cursor.rowcount == 1

    def recover_stale(
        self, *, now: datetime | None = None
    ) -> list[StoredInvocation]:
        """Move every expired ``running`` row to explicit ``interrupted``.

        This is a reconciliation signal, not a retry. The caller must not
        execute the action again: an external system may already have applied
        it. Rows keep their owner/heartbeat evidence for investigation.
        """
        current = now or datetime.now(UTC)
        recovered: list[StoredInvocation] = []
        with closing(self._connect()) as db:
            rows = db.execute(
                """
                SELECT * FROM invocations
                 WHERE status='running'
                   AND (lease_expires_at IS NULL OR lease_expires_at < ?)
                """,
                (_iso(current),),
            ).fetchall()
            for row in rows:
                updated = self._mark_interrupted(db, self._row(row), current)
                if updated is not None:
                    recovered.append(updated)
            db.commit()
        return recovered

    def record_event(
        self, invocation_id: str, event: str, detail: dict[str, Any] | None = None
    ) -> None:
        with closing(self._connect()) as db:
            db.execute(
                """
                INSERT INTO invocation_events(invocation_id, event, detail_json, created_at)
                VALUES (?,?,?,?)
                """,
                (invocation_id, event, json.dumps(detail or {}, default=str), _now()),
            )
            db.commit()

    def get(self, invocation_id: str) -> StoredInvocation | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM invocations WHERE invocation_id=?", (invocation_id,)
            ).fetchone()
        return self._row(row) if row else None

    def find_by_key(
        self, principal_id: str, idempotency_key: str
    ) -> StoredInvocation | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM invocations WHERE principal_id=? AND idempotency_key=?",
                (principal_id, idempotency_key),
            ).fetchone()
        return self._row(row) if row else None

    def events(self, invocation_id: str) -> list[dict[str, Any]]:
        """Return the durable audit trail for one invocation."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT event, detail_json, created_at FROM invocation_events "
                "WHERE invocation_id=? ORDER BY id",
                (invocation_id,),
            ).fetchall()
        return [
            {
                "event": row["event"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def record_observation(
        self,
        invocation_id: str,
        *,
        verification_status: str,
        confidence: float,
        observed_state: dict[str, Any],
        evidence: dict[str, Any],
        decision: dict[str, Any],
    ) -> None:
        """Persist verification evidence for an indeterminate invocation."""
        with closing(self._connect()) as db:
            db.execute(
                """
                INSERT INTO invocation_observations(
                    invocation_id, verification_status, confidence,
                    observed_state_json, evidence_json, decision_json, created_at
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    invocation_id,
                    verification_status,
                    float(confidence),
                    json.dumps(observed_state, default=str, ensure_ascii=False),
                    json.dumps(evidence, default=str, ensure_ascii=False),
                    json.dumps(decision, default=str, ensure_ascii=False),
                    _now(),
                ),
            )
            db.commit()

    def observations(self, invocation_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM invocation_observations WHERE invocation_id=? ORDER BY id",
                (invocation_id,),
            ).fetchall()
        return [
            {
                "verification_status": row["verification_status"],
                "confidence": row["confidence"],
                "observed_state": json.loads(row["observed_state_json"]),
                "evidence": json.loads(row["evidence_json"]),
                "decision": json.loads(row["decision_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def apply_reconciliation(
        self,
        invocation_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> bool:
        """Resolve an ``interrupted`` row from verified external evidence.

        Only an interrupted row can be reconciled, and the write is conditional
        so a concurrent reconciliation cannot overwrite the first decision.
        """
        with closing(self._connect()) as db:
            cursor = db.execute(
                """
                UPDATE invocations SET status=?, result_json=?, error=?,
                    completed_at=?
                WHERE invocation_id=? AND status='interrupted'
                """,
                (
                    status,
                    json.dumps(result, default=str) if result is not None else None,
                    error,
                    _now(),
                    invocation_id,
                ),
            )
            updated = cursor.rowcount == 1
            if updated:
                db.execute(
                    """
                    INSERT INTO invocation_events(invocation_id, event, detail_json, created_at)
                    VALUES (?,?,?,?)
                    """,
                    (
                        invocation_id,
                        "reconciliation_decision",
                        json.dumps(
                            {"status": status, "error": error}, default=str
                        ),
                        _now(),
                    ),
                )
            db.commit()
        return updated


def new_invocation_id() -> str:
    return str(uuid.uuid4())
