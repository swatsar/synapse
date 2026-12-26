"""Shared, lease-based in-flight counter for provider operations.

Used by OmniRouter dispatch, adapter probes and destructive provider changes.
The counter lives in SQLite so independent workers see the same active calls;
rows expire if a worker dies mid-call.
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterator

PROTOCOL_VERSION = "1.0"
_DEFAULT_LEASE_SECONDS = 300


def _path() -> Path:
    configured = os.getenv("SYNAPSE_PROVIDER_ACTIVITY_DB")
    if configured:
        return Path(configured).expanduser().resolve()
    root = Path(os.getenv("SYNAPSE_WORKSPACE_ROOT", os.getcwd())).expanduser().resolve()
    return root / ".synapse" / "provider_activity.sqlite3"


def _connect() -> sqlite3.Connection:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    db.execute(
        "CREATE TABLE IF NOT EXISTS provider_activity("
        " token TEXT PRIMARY KEY, provider_id TEXT NOT NULL,"
        " started_at TEXT NOT NULL, expires_at TEXT NOT NULL)"
    )
    return db


def active_count(provider_id: str) -> int:
    now = datetime.now(UTC).isoformat()
    with closing(_connect()) as db:
        db.execute("DELETE FROM provider_activity WHERE expires_at <= ?", (now,))
        db.commit()
        row = db.execute(
            "SELECT COUNT(*) FROM provider_activity WHERE provider_id=?", (provider_id,)
        ).fetchone()
    return int(row[0])


@contextmanager
def track(provider_id: str, *, lease_seconds: int = _DEFAULT_LEASE_SECONDS) -> Iterator[None]:
    token = uuid.uuid4().hex
    started = datetime.now(UTC)
    expires = started + timedelta(seconds=lease_seconds)
    with closing(_connect()) as db:
        db.execute(
            "INSERT INTO provider_activity(token,provider_id,started_at,expires_at) "
            "VALUES (?,?,?,?)",
            (token, provider_id, started.isoformat(), expires.isoformat()),
        )
        db.commit()
    try:
        yield
    finally:
        with closing(_connect()) as db:
            db.execute("DELETE FROM provider_activity WHERE token=?", (token,))
            db.commit()


def enter(provider_id: str, *, lease_seconds: int = _DEFAULT_LEASE_SECONDS) -> str:
    """Register one in-flight call and return its release token."""
    token = uuid.uuid4().hex
    started = datetime.now(UTC)
    expires = started + timedelta(seconds=lease_seconds)
    with closing(_connect()) as db:
        db.execute(
            "INSERT INTO provider_activity(token,provider_id,started_at,expires_at) "
            "VALUES (?,?,?,?)",
            (token, provider_id, started.isoformat(), expires.isoformat()),
        )
        db.commit()
    return token


def exit(token: str) -> None:
    """Release a previously registered in-flight call."""
    with closing(_connect()) as db:
        db.execute("DELETE FROM provider_activity WHERE token=?", (token,))
        db.commit()


def clear(provider_id: str) -> None:
    """Emergency cleanup after a confirmed completed operation."""
    with closing(_connect()) as db:
        db.execute("DELETE FROM provider_activity WHERE provider_id=?", (provider_id,))
        db.commit()
