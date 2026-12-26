"""Durable checkpoint storage.

Checkpoints are the only record of state before a high-risk action. Keeping
them in a process-local dictionary meant a restart erased every rollback
target, so the store below writes each verified checkpoint to SQLite and can
reconstruct it in a new process.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from synapse.core import checkpoint
from synapse.core.checkpoint import Checkpoint

# Persisted rows materialize the versioned ``Checkpoint`` model, so reuse its
# protocol version rather than introducing a second, independent constant.
PROTOCOL_VERSION: str = checkpoint.PROTOCOL_VERSION


class SqliteCheckpointStore:
    """SQLite-backed checkpoint persistence.

    The store keeps the current state, the original state needed for rollback,
    the integrity hash and the owning task/run. It uses one short-lived
    connection per operation so the synchronous checkpoint API stays usable
    from any event loop without sharing a connection across threads.
    """

    protocol_version: ClassVar[str] = PROTOCOL_VERSION

    def __init__(self, db_path: str | Path):
        self.db_path = str(Path(db_path).expanduser().resolve())
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS checkpoints(
                    checkpoint_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    task_id TEXT,
                    run_id TEXT,
                    state_json TEXT NOT NULL,
                    original_state_json TEXT NOT NULL,
                    security_hash TEXT NOT NULL,
                    is_active INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS checkpoints_task
                    ON checkpoints(task_id, created_at);
                """
            )
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _encode(state: dict[str, Any]) -> str:
        return json.dumps(state, sort_keys=True, default=str)

    def save(
        self,
        checkpoint: Checkpoint,
        original_state: dict[str, Any] | None = None,
    ) -> None:
        """Insert or update a checkpoint record."""
        original = checkpoint.state if original_state is None else original_state
        now = datetime.now(UTC).timestamp()
        with closing(self._connect()) as db:
            db.execute(
                """
                INSERT INTO checkpoints(
                    checkpoint_id, agent_id, session_id, task_id, run_id,
                    state_json, original_state_json, security_hash,
                    is_active, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(checkpoint_id) DO UPDATE SET
                    state_json=excluded.state_json,
                    original_state_json=excluded.original_state_json,
                    security_hash=excluded.security_hash,
                    is_active=excluded.is_active,
                    updated_at=excluded.updated_at
                """,
                (
                    checkpoint.checkpoint_id,
                    checkpoint.agent_id,
                    checkpoint.session_id,
                    checkpoint.task_id,
                    checkpoint.run_id,
                    self._encode(checkpoint.state),
                    self._encode(original),
                    checkpoint.security_hash,
                    int(checkpoint.is_active),
                    checkpoint.created_at,
                    now,
                ),
            )
            db.commit()

    def load(self, checkpoint_id: str) -> tuple[Checkpoint, dict[str, Any]] | None:
        """Load a checkpoint and the original state used for rollback."""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM checkpoints WHERE checkpoint_id=?",
                (str(checkpoint_id),),
            ).fetchone()
        if row is None:
            return None
        state = json.loads(row["state_json"])
        original = json.loads(row["original_state_json"])
        checkpoint = Checkpoint(
            checkpoint_id=row["checkpoint_id"],
            agent_id=row["agent_id"],
            session_id=row["session_id"],
            task_id=row["task_id"],
            run_id=row["run_id"],
            state=state,
            created_at=row["created_at"],
            is_active=bool(row["is_active"]),
            security_hash=row["security_hash"],
        )
        # `Checkpoint` uses a private attribute for the rollback target; it is
        # not a Pydantic field and therefore must be attached after loading.
        checkpoint._original_state = original
        return checkpoint, original

    def delete(self, checkpoint_id: str) -> bool:
        with closing(self._connect()) as db:
            cursor = db.execute(
                "DELETE FROM checkpoints WHERE checkpoint_id=?",
                (str(checkpoint_id),),
            )
            db.commit()
        return cursor.rowcount == 1
