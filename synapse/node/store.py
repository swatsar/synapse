"""Durable node registry, enrollment and dispatch state.

This is a control-plane store for remote assignments; leases and invocation
identity still come from the existing InvocationService/InvocationStore.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "1.0"


def _now() -> str:
    return datetime.now(UTC).isoformat()


class NodeRuntimeStore:
    def __init__(self, path: str | Path):
        self.path = str(Path(path).expanduser().resolve())
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS enrollment_tokens(
                    token_hash TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
                    allowed_capabilities TEXT NOT NULL, expires_at TEXT NOT NULL,
                    consumed_at TEXT, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS nodes(
                    node_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
                    display_name TEXT NOT NULL, protocol_version TEXT NOT NULL,
                    certificate_fingerprint TEXT NOT NULL,
                    authorized_capabilities TEXT NOT NULL,
                    advertised_capabilities TEXT NOT NULL,
                    trust_state TEXT NOT NULL, last_heartbeat TEXT,
                    registered_at TEXT NOT NULL, credential_expires_at TEXT NOT NULL,
                    revoked_at TEXT, receipt_key_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS node_dispatches(
                    invocation_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL, node_id TEXT NOT NULL,
                    action_key TEXT NOT NULL, params_fingerprint TEXT NOT NULL,
                    delegated_capabilities TEXT NOT NULL, deadline TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL, fencing_generation INTEGER NOT NULL,
                    delegated_token TEXT, max_concurrent INTEGER NOT NULL DEFAULT 2,
                    trace_id TEXT, status TEXT NOT NULL, acknowledged_at TEXT,
                    receipt_json TEXT, result_json TEXT, reconciliation_state TEXT,
                    created_at TEXT NOT NULL, completed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS node_dispatches_pending
                    ON node_dispatches(node_id, status, created_at);
                CREATE TABLE IF NOT EXISTS node_events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invocation_id TEXT, node_id TEXT, event TEXT NOT NULL,
                    detail_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                """
            )
            for table, column, definition in (
                ("nodes", "max_concurrent", "INTEGER NOT NULL DEFAULT 2"),
                ("node_dispatches", "delegated_token", "TEXT"),
                ("node_dispatches", "max_concurrent", "INTEGER NOT NULL DEFAULT 2"),
            ):
                columns = {
                    row["name"]
                    for row in db.execute(f"PRAGMA table_info({table})").fetchall()
                }
                if column not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _event(db, invocation_id, node_id, event, detail) -> None:
        db.execute(
            "INSERT INTO node_events(invocation_id,node_id,event,detail_json,created_at) "
            "VALUES (?,?,?,?,?)",
            (invocation_id, node_id, event, json.dumps(detail, default=str), _now()),
        )

    # Enrollment -----------------------------------------------------------
    def create_enrollment_token(
        self,
        *,
        tenant_id: str,
        allowed_capabilities: list[str],
        ttl_seconds: int = 300,
    ) -> str:
        token = f"enroll_{secrets.token_urlsafe(32)}"
        digest = hashlib.sha256(token.encode()).hexdigest()
        expires = (datetime.now(UTC) + timedelta(seconds=ttl_seconds)).isoformat()
        with closing(self._connect()) as db:
            db.execute(
                "INSERT INTO enrollment_tokens(token_hash,tenant_id,allowed_capabilities,"
                "expires_at,created_at) VALUES (?,?,?,?,?)",
                (digest, tenant_id, json.dumps(sorted(allowed_capabilities)), expires, _now()),
            )
            db.commit()
        return token

    def consume_enrollment_token(self, token: str) -> dict[str, Any] | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM enrollment_tokens WHERE token_hash=?", (digest,)
            ).fetchone()
            if row is None or row["consumed_at"] or row["expires_at"] <= _now():
                db.commit()
                return None
            updated = db.execute(
                "UPDATE enrollment_tokens SET consumed_at=? WHERE token_hash=? "
                "AND consumed_at IS NULL AND expires_at > ?",
                (_now(), digest, _now()),
            ).rowcount
            db.commit()
        if not updated:
            return None
        return {
            "tenant_id": row["tenant_id"],
            "allowed_capabilities": json.loads(row["allowed_capabilities"]),
        }

    # Nodes ----------------------------------------------------------------
    def register_node(
        self,
        *,
        node_id: str,
        tenant_id: str,
        display_name: str,
        certificate_fingerprint: str,
        authorized_capabilities: list[str],
        advertised_capabilities: list[str],
        receipt_key: str,
        credential_ttl_seconds: int = 3600,
        max_concurrent: int = 2,
    ) -> dict[str, Any]:
        record = {
            "node_id": node_id,
            "tenant_id": tenant_id,
            "display_name": display_name,
            "protocol_version": PROTOCOL_VERSION,
            "certificate_fingerprint": certificate_fingerprint,
            "authorized_capabilities": sorted(authorized_capabilities),
            "advertised_capabilities": sorted(advertised_capabilities),
            "trust_state": "pending",
            "last_heartbeat": None,
            "registered_at": _now(),
            "credential_expires_at": (
                datetime.now(UTC) + timedelta(seconds=credential_ttl_seconds)
            ).isoformat(),
            "receipt_key_hash": hashlib.sha256(receipt_key.encode()).hexdigest(),
            "max_concurrent": max(1, int(max_concurrent)),
        }
        with closing(self._connect()) as db:
            db.execute(
                """
                INSERT OR REPLACE INTO nodes(
                    node_id,tenant_id,display_name,protocol_version,
                    certificate_fingerprint,authorized_capabilities,
                    advertised_capabilities,trust_state,last_heartbeat,
                    registered_at,credential_expires_at,receipt_key_hash,max_concurrent
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    record["node_id"], record["tenant_id"], record["display_name"],
                    record["protocol_version"], record["certificate_fingerprint"],
                    json.dumps(record["authorized_capabilities"]),
                    json.dumps(record["advertised_capabilities"]),
                    record["trust_state"], record["last_heartbeat"],
                    record["registered_at"], record["credential_expires_at"],
                    record["receipt_key_hash"],
                    record["max_concurrent"],
                ),
            )
            self._event(db, None, node_id, "node_registered", {"trust_state": "pending"})
            db.commit()
        return record

    @staticmethod
    def _node(row: sqlite3.Row) -> dict[str, Any]:
        record = dict(row)
        record["authorized_capabilities"] = json.loads(row["authorized_capabilities"] or "[]")
        record["advertised_capabilities"] = json.loads(row["advertised_capabilities"] or "[]")
        return record

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM nodes WHERE node_id=?", (node_id,)).fetchone()
        return self._node(row) if row else None

    def list_nodes(self, tenant_id: str | None = None) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            if tenant_id:
                rows = db.execute("SELECT * FROM nodes WHERE tenant_id=?", (tenant_id,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM nodes").fetchall()
        return [self._node(row) for row in rows]

    def trust_node(self, node_id: str) -> bool:
        with closing(self._connect()) as db:
            updated = db.execute(
                "UPDATE nodes SET trust_state='trusted' WHERE node_id=? AND trust_state='pending'",
                (node_id,),
            ).rowcount
            if updated:
                self._event(db, None, node_id, "node_trusted", {})
            db.commit()
        return bool(updated)

    def revoke_node(self, node_id: str) -> bool:
        with closing(self._connect()) as db:
            updated = db.execute(
                "UPDATE nodes SET trust_state='revoked', revoked_at=? WHERE node_id=? "
                "AND trust_state!='revoked'",
                (_now(), node_id),
            ).rowcount
            if updated:
                self._event(db, None, node_id, "node_revoked", {})
            db.commit()
        return bool(updated)

    def heartbeat(self, node_id: str) -> bool:
        with closing(self._connect()) as db:
            updated = db.execute(
                "UPDATE nodes SET last_heartbeat=? WHERE node_id=? AND trust_state='trusted' "
                "AND credential_expires_at > ?",
                (_now(), node_id, _now()),
            ).rowcount
            db.commit()
        return bool(updated)

    # Dispatches -----------------------------------------------------------
    def create_dispatch(
        self, request: dict[str, Any], *, fencing_generation: int
    ) -> dict[str, Any]:
        record = dict(request)
        record.update(
            {
                "fencing_generation": fencing_generation,
                "status": "pending",
                "acknowledged_at": None,
                "receipt_json": None,
                "result_json": None,
                "reconciliation_state": None,
                "created_at": _now(),
                "completed_at": None,
            }
        )
        with closing(self._connect()) as db:
            db.execute(
                """
                INSERT OR IGNORE INTO node_dispatches(
                    invocation_id,task_id,tenant_id,node_id,action_key,
                    params_fingerprint,delegated_capabilities,deadline,
                    idempotency_key,fencing_generation,trace_id,status,
                    reconciliation_state,created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',NULL,?)
                """,
                (
                    record["invocation_id"], record["task_id"], record["tenant_id"],
                    record["node_id"], record["action_key"],
                    record["params_fingerprint"],
                    json.dumps(sorted(record["delegated_capabilities"])),
                    record["deadline"], record["idempotency_key"],
                    fencing_generation, record.get("trace_id"), record["created_at"],
                ),
            )
            db.commit()
            self._event(db, record["invocation_id"], record["node_id"], "dispatch_created", {
                "fencing_generation": fencing_generation,
                "action_key": record["action_key"],
            })
            db.commit()
        return self.get_dispatch(record["invocation_id"])

    @staticmethod
    def _dispatch(row: sqlite3.Row) -> dict[str, Any]:
        record = dict(row)
        record["delegated_capabilities"] = json.loads(row["delegated_capabilities"] or "[]")
        record["receipt"] = json.loads(row["receipt_json"]) if row["receipt_json"] else None
        record["result"] = json.loads(row["result_json"]) if row["result_json"] else None
        return record

    def get_dispatch(self, invocation_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM node_dispatches WHERE invocation_id=?", (invocation_id,)
            ).fetchone()
        return self._dispatch(row) if row else None

    def active_dispatches(self, node_id: str) -> int:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) FROM node_dispatches WHERE node_id=? "
                "AND status IN ('pending','dispatched')",
                (node_id,),
            ).fetchone()
        return int(row[0])

    def poll_dispatch(self, node_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM node_dispatches WHERE node_id=? AND status='pending' "
                "AND delegated_token IS NOT NULL AND delegated_token != '' "
                "ORDER BY created_at LIMIT 1",
                (node_id,),
            ).fetchone()
            if row is None:
                db.commit()
                return None
            updated = db.execute(
                "UPDATE node_dispatches SET status='dispatched', acknowledged_at=? "
                "WHERE invocation_id=? AND status='pending'",
                (_now(), row["invocation_id"]),
            ).rowcount
            db.commit()
        if not updated:
            return None
        record = self._dispatch(row)
        record["status"] = "dispatched"
        return record

    def complete_dispatch(
        self,
        invocation_id: str,
        *,
        status: str,
        receipt: dict[str, Any],
        result: dict[str, Any] | None,
        reconciliation_state: str | None = None,
    ) -> bool:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM node_dispatches WHERE invocation_id=?", (invocation_id,)
            ).fetchone()
            if row is None or row["status"] in {"succeeded", "failed", "interrupted"}:
                db.commit()
                return False
            updated = db.execute(
                "UPDATE node_dispatches SET status=?, receipt_json=?, result_json=?, "
                "reconciliation_state=?, completed_at=? WHERE invocation_id=? "
                "AND status NOT IN ('succeeded','failed','interrupted')",
                (
                    status, json.dumps(receipt, default=str),
                    json.dumps(result, default=str) if result is not None else None,
                    reconciliation_state, _now(), invocation_id,
                ),
            ).rowcount
            if updated:
                self._event(db, invocation_id, row["node_id"], "dispatch_completed", {
                    "status": status,
                    "reconciliation_state": reconciliation_state,
                })
            db.commit()
        return bool(updated)

    def events(self, invocation_id: str | None = None) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            if invocation_id:
                rows = db.execute(
                    "SELECT event,detail_json,created_at FROM node_events "
                    "WHERE invocation_id=? ORDER BY id",
                    (invocation_id,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT event,detail_json,created_at FROM node_events ORDER BY id"
                ).fetchall()
        return [
            {
                "event": row["event"],
                "detail": json.loads(row["detail_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    @staticmethod
    def dispatch_token(key: str, dispatch: dict[str, Any]) -> str:
        """Short-lived, action-scoped delegation token derived from the node key."""
        payload = {
            field: dispatch.get(field)
            for field in (
                "invocation_id", "node_id", "tenant_id", "action_key",
                "params_fingerprint", "delegated_capabilities", "deadline",
                "idempotency_key", "fencing_generation",
            )
        }
        payload["delegated_capabilities"] = sorted(payload.get("delegated_capabilities") or [])
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
        return hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()

    @staticmethod
    def verify_dispatch_token(key: str, dispatch: dict[str, Any], token: str) -> bool:
        expected = NodeRuntimeStore.dispatch_token(key, dispatch)
        return bool(token) and hmac.compare_digest(expected, token)

    def set_dispatch_token(self, invocation_id: str, token: str) -> None:
        with closing(self._connect()) as db:
            db.execute(
                "UPDATE node_dispatches SET delegated_token=? WHERE invocation_id=?",
                (token, invocation_id),
            )
            db.commit()

    @staticmethod
    def receipt_hmac(key: str, receipt: dict[str, Any]) -> str:
        payload = json.dumps(
            {k: v for k, v in receipt.items() if k not in {"receipt_hmac", "_receipt_key"}},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()
