"""SQLite-backed store for User Development Vectors."""
from __future__ import annotations

PROTOCOL_VERSION = "1.0"

import gc
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from synapse.development.models import UserDevelopmentVector


class DevelopmentVectorStore:
    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._db: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    def _connect(self) -> sqlite3.Connection:
        if self._db is None:
            if self.db_path != ":memory:":
                Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
            self._db.row_factory = sqlite3.Row
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS development_vectors (
                    vector_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL DEFAULT '',
                    workspace_id TEXT NOT NULL DEFAULT '',
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )"""
            )
            self._db.commit()
        return self._db

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
        gc.collect()

    def save(self, vector: UserDevelopmentVector) -> UserDevelopmentVector:
        with self._lock:
            db = self._connect()
            payload = json.dumps(vector.to_dict(), ensure_ascii=False, sort_keys=True)
            db.execute(
                """INSERT INTO development_vectors(vector_id, owner_id, workspace_id, version, updated_at, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(vector_id) DO UPDATE SET
                     owner_id=excluded.owner_id,
                     workspace_id=excluded.workspace_id,
                     version=excluded.version,
                     updated_at=excluded.updated_at,
                     payload_json=excluded.payload_json""",
                (
                    vector.vector_id,
                    vector.owner_id,
                    vector.workspace_id,
                    vector.version,
                    vector.updated_at,
                    payload,
                ),
            )
            db.commit()
            return vector

    def get(self, vector_id: str) -> UserDevelopmentVector | None:
        with self._lock:
            db = self._connect()
            row = db.execute(
                "SELECT payload_json FROM development_vectors WHERE vector_id=?", (vector_id,)
            ).fetchone()
            if row is None:
                return None
            return UserDevelopmentVector.from_dict(json.loads(row["payload_json"]))

    def get_latest_for_owner(self, owner_id: str, workspace_id: str = "") -> UserDevelopmentVector | None:
        with self._lock:
            db = self._connect()
            row = db.execute(
                """SELECT payload_json FROM development_vectors
                   WHERE owner_id=? AND workspace_id=?
                   ORDER BY version DESC, updated_at DESC, rowid DESC LIMIT 1""",
                (owner_id, workspace_id),
            ).fetchone()
            if row is None:
                return None
            return UserDevelopmentVector.from_dict(json.loads(row["payload_json"]))

    def list_vectors(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            db = self._connect()
            rows = db.execute(
                "SELECT vector_id, owner_id, workspace_id, version, updated_at FROM development_vectors ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(limit, 1000)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete(self, vector_id: str) -> bool:
        with self._lock:
            db = self._connect()
            cur = db.execute("DELETE FROM development_vectors WHERE vector_id=?", (vector_id,))
            db.commit()
            return cur.rowcount > 0