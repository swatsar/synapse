"""Durable budget reservations and settlement for metered AI calls.

This is a *control* ledger, not a claim about the provider's real invoice. It
tracks confirmed, estimated and unknown usage separately, never treats an
unknown price as zero, and reserves atomically so concurrent calls cannot spend
the same remaining balance twice.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "1.0"


def _now() -> str:
    return datetime.now(UTC).isoformat()


class BudgetExceeded(Exception):
    """Raised when a reservation would exceed the configured limit."""


@dataclass(frozen=True)
class Reservation:
    entry_id: str
    invocation_id: str
    budget_id: str
    reserved_usd: float
    cost_status: str  # confirmed | estimated | unknown
    already_reserved: bool = False


def _price_for(tier: str | None) -> tuple[float | None, str]:
    """Return (price per call, status) from server configuration only."""
    key = (tier or "unknown").strip().lower()
    env_name = f"SYNAPSE_BUDGET_PRICE_{key.upper()}"
    raw = os.getenv(env_name)
    if raw is None:
        return None, "unknown"
    try:
        price = float(raw)
    except ValueError:
        return None, "unknown"
    if price < 0:
        return None, "unknown"
    return price, "estimated"


class BudgetLedger:
    """SQLite-backed budget state with atomic reservation and settlement."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(Path(db_path).expanduser().resolve())
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS budgets(
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    principal_id TEXT,
                    workspace_id TEXT,
                    period_start TEXT NOT NULL,
                    period_end TEXT,
                    limit_usd REAL NOT NULL,
                    reserved_usd REAL NOT NULL DEFAULT 0,
                    settled_usd REAL NOT NULL DEFAULT 0,
                    unknown_usd REAL NOT NULL DEFAULT 0,
                    version INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE(tenant_id, principal_id, workspace_id, period_start)
                );
                CREATE TABLE IF NOT EXISTS budget_entries(
                    id TEXT PRIMARY KEY,
                    invocation_id TEXT NOT NULL UNIQUE,
                    budget_id TEXT NOT NULL,
                    action_key TEXT NOT NULL,
                    provider TEXT,
                    model TEXT,
                    estimated_usd REAL,
                    reserved_usd REAL NOT NULL,
                    actual_usd REAL,
                    cost_status TEXT NOT NULL,
                    usage_json TEXT NOT NULL,
                    provider_retries INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    settled_at TEXT
                );
                CREATE TABLE IF NOT EXISTS budget_events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    budget_id TEXT NOT NULL,
                    invocation_id TEXT,
                    event TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _event(db, budget_id, invocation_id, event, detail) -> None:
        db.execute(
            "INSERT INTO budget_events(budget_id, invocation_id, event, detail_json, created_at) "
            "VALUES (?,?,?,?,?)",
            (
                budget_id,
                invocation_id,
                event,
                json.dumps(detail, default=str, ensure_ascii=False),
                _now(),
            ),
        )

    def ensure_budget(
        self,
        tenant_id: str,
        limit_usd: float,
        *,
        principal_id: str | None = None,
        workspace_id: str | None = None,
        period_start: str | None = None,
        period_end: str | None = None,
    ) -> dict[str, Any]:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM budgets WHERE tenant_id=? AND principal_id IS ? "
                "AND workspace_id IS ? AND period_start=?",
                (tenant_id, principal_id, workspace_id, period_start or _now()),
            ).fetchone()
            if row is None:
                budget_id = f"budget_{uuid.uuid4().hex}"
                db.execute(
                    "INSERT INTO budgets(id,tenant_id,principal_id,workspace_id,period_start,"
                    "period_end,limit_usd,created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        budget_id, tenant_id, principal_id, workspace_id,
                        period_start or _now(), period_end, float(limit_usd), _now(),
                    ),
                )
                self._event(db, budget_id, None, "budget_created", {"limit_usd": limit_usd})
                db.commit()
                row = db.execute("SELECT * FROM budgets WHERE id=?", (budget_id,)).fetchone()
            else:
                db.commit()
            return dict(row)

    def reserve(
        self,
        *,
        tenant_id: str,
        invocation_id: str,
        action_key: str,
        provider: str | None = None,
        model: str | None = None,
        cost_tier: str | None = None,
        principal_id: str | None = None,
        workspace_id: str | None = None,
        estimated_usd: float | None = None,
    ) -> Reservation:
        """Atomically verify the limit and reserve a conservative amount."""
        price, status = _price_for(cost_tier)
        if estimated_usd is None:
            estimated_usd = price
        if estimated_usd is None:
            raw = os.getenv("SYNAPSE_BUDGET_UNKNOWN_RESERVE_USD", "0.05")
            try:
                estimated_usd = float(raw)
            except ValueError:
                estimated_usd = 0.05
            status = "unknown"
        amount = max(0.0, float(estimated_usd))

        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM budget_entries WHERE invocation_id=?", (invocation_id,)
            ).fetchone()
            if existing is not None:
                db.commit()
                return Reservation(
                    existing["id"], invocation_id, existing["budget_id"],
                    existing["reserved_usd"], existing["cost_status"], True,
                )
            budget = db.execute(
                "SELECT * FROM budgets WHERE tenant_id=? AND principal_id IS ? "
                "AND workspace_id IS ? ORDER BY created_at DESC LIMIT 1",
                (tenant_id, principal_id, workspace_id),
            ).fetchone()
            if budget is None and principal_id is not None:
                # A tenant/workspace budget also covers principals that do not
                # have an individual scoped budget.
                budget = db.execute(
                    "SELECT * FROM budgets WHERE tenant_id=? AND principal_id IS NULL "
                    "AND workspace_id IS ? ORDER BY created_at DESC LIMIT 1",
                    (tenant_id, workspace_id),
                ).fetchone()
            if budget is None:
                db.rollback()
                raise BudgetExceeded("no budget configured for tenant")
            used = (
                budget["reserved_usd"]
                + budget["settled_usd"]
                + budget["unknown_usd"]
                + amount
            )
            if used > float(budget["limit_usd"]):
                db.rollback()
                raise BudgetExceeded(
                    f"budget exhausted: {used:.6f} > {budget['limit_usd']:.6f}"
                )
            entry_id = f"budget_entry_{uuid.uuid4().hex}"
            db.execute(
                "INSERT INTO budget_entries(id,invocation_id,budget_id,action_key,provider,model,"
                "estimated_usd,reserved_usd,cost_status,usage_json,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    entry_id, invocation_id, budget["id"], action_key, provider, model,
                    amount, amount, status, "{}", _now(),
                ),
            )
            db.execute(
                "UPDATE budgets SET reserved_usd=reserved_usd+?, version=version+1 WHERE id=?",
                (amount, budget["id"]),
            )
            self._event(
                db, budget["id"], invocation_id, "budget_reserved",
                {"amount_usd": amount, "cost_status": status, "model": model},
            )
            db.commit()
        return Reservation(entry_id, invocation_id, budget["id"], amount, status)

    def settle(
        self,
        invocation_id: str,
        *,
        actual_usd: float | None,
        usage: dict[str, Any] | None = None,
        provider_retries: int = 0,
        cost_status: str | None = None,
    ) -> dict[str, Any] | None:
        """Replace a reservation with observed usage; unknown cost stays counted."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            entry = db.execute(
                "SELECT * FROM budget_entries WHERE invocation_id=?", (invocation_id,)
            ).fetchone()
            if entry is None or entry["settled_at"] is not None:
                db.commit()
                return None
            reserved = float(entry["reserved_usd"])
            if actual_usd is None:
                final_status = "unknown"
                delta_settled = 0.0
                delta_unknown = reserved
            else:
                actual = max(0.0, float(actual_usd))
                final_status = cost_status or "confirmed"
                delta_settled = actual
                delta_unknown = 0.0
            db.execute(
                "UPDATE budget_entries SET actual_usd=?, cost_status=?, usage_json=?, "
                "provider_retries=?, settled_at=? WHERE id=?",
                (
                    actual_usd, final_status,
                    json.dumps(usage or {}, default=str, ensure_ascii=False),
                    int(provider_retries), _now(), entry["id"],
                ),
            )
            # Release the unused portion of the reservation, never below zero.
            released = max(0.0, reserved - (delta_settled if delta_settled else 0.0))
            db.execute(
                "UPDATE budgets SET reserved_usd=MAX(0, reserved_usd-?), "
                "settled_usd=settled_usd+?, unknown_usd=unknown_usd+?, version=version+1 "
                "WHERE id=?",
                (reserved, delta_settled, delta_unknown, entry["budget_id"]),
            )
            self._event(
                db, entry["budget_id"], invocation_id, "budget_settled",
                {
                    "actual_usd": actual_usd,
                    "cost_status": final_status,
                    "provider_retries": int(provider_retries),
                    "released_unused": released,
                },
            )
            db.commit()
            row = db.execute(
                "SELECT * FROM budget_entries WHERE invocation_id=?", (invocation_id,)
            ).fetchone()
        return dict(row)

    def mark_unknown(self, invocation_id: str, reason: str) -> None:
        """An interrupted call keeps its reservation as unknown cost."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            entry = db.execute(
                "SELECT * FROM budget_entries WHERE invocation_id=?", (invocation_id,)
            ).fetchone()
            if entry is None or entry["settled_at"] is not None:
                db.commit()
                return
            reserved = float(entry["reserved_usd"])
            db.execute(
                "UPDATE budget_entries SET cost_status='unknown', settled_at=?, "
                "usage_json=? WHERE id=?",
                (
                    _now(),
                    json.dumps({"reason": reason}, ensure_ascii=False),
                    entry["id"],
                ),
            )
            db.execute(
                "UPDATE budgets SET reserved_usd=MAX(0, reserved_usd-?), "
                "unknown_usd=unknown_usd+?, version=version+1 WHERE id=?",
                (reserved, reserved, entry["budget_id"]),
            )
            self._event(
                db, entry["budget_id"], invocation_id, "budget_cost_unknown",
                {"amount_usd": reserved, "reason": reason},
            )
            db.commit()

    def entry(self, invocation_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM budget_entries WHERE invocation_id=?", (invocation_id,)
            ).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["usage"] = json.loads(row["usage_json"] or "{}")
        return record

    def summary(self, tenant_id: str) -> dict[str, Any]:
        with closing(self._connect()) as db:
            budgets = db.execute(
                "SELECT * FROM budgets WHERE tenant_id=? ORDER BY created_at DESC",
                (tenant_id,),
            ).fetchall()
        summaries = []
        for budget in budgets:
            limit = float(budget["limit_usd"])
            used = (
                float(budget["reserved_usd"])
                + float(budget["settled_usd"])
                + float(budget["unknown_usd"])
            )
            summaries.append(
                {
                    "budget_id": budget["id"],
                    "limit_usd": limit,
                    "reserved_usd": budget["reserved_usd"],
                    "settled_usd": budget["settled_usd"],
                    "unknown_usd": budget["unknown_usd"],
                    "remaining_usd": max(0.0, limit - used),
                    "version": budget["version"],
                }
            )
        return {
            "tenant_id": tenant_id,
            "budgets": summaries,
            "protocol_version": PROTOCOL_VERSION,
        }

    def events(self, invocation_id: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT event, detail_json, created_at FROM budget_events "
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
