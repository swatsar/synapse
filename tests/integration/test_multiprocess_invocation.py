"""Multi-process safety of the durable invocation ledger.

Every worker opens its own SQLite connection and store instance in a separate
OS process. No process-local lock is used as a substitute for transactions.
"""

from __future__ import annotations

import asyncio
import multiprocessing as mp
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from synapse.api.invocation_service import InvocationService
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation import (
    ActionManifest,
    InvocationRequest,
    InvocationStatus,
    Principal,
    action_fingerprint,
)
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority

TEST_FINGERPRINT = action_fingerprint("test", "action", {})


# ---------------------------------------------------------------------------
# Module-level workers (must be picklable for spawn)
# ---------------------------------------------------------------------------
def _claim_worker(db_path: str, key: str, invocation_id: str, queue) -> None:
    store = SqliteInvocationStore(db_path)
    result = store.claim(
        invocation_id=invocation_id,
        principal_id="local:operator",
        idempotency_key=key,
        action_key="test/action",
        fingerprint="fp",
        lease_seconds=30,
    )
    queue.put({"kind": result.kind, "owner": result.owner_id})


def _heartbeat_worker(db_path: str, invocation_id: str, owner: str, started, queue) -> None:
    store = SqliteInvocationStore(db_path)
    outcomes = []
    started.set()
    for _ in range(40):
        outcomes.append(store.heartbeat(invocation_id, owner, 30))
        if not outcomes[-1]:
            break
        time.sleep(0.02)
    queue.put(
        {
            "heartbeats": outcomes,
            "finish": store.finish(invocation_id, status="success", owner_id=owner),
        }
    )


def _consume_worker(db_path: str, approval_id: str, fingerprint: str, invocation_id: str, queue) -> None:
    authority = ApprovalAuthority(WorkspaceStore(db_path))
    queue.put(
        authority.consume(
            approval_id, fingerprint, invocation_id, principal_id="alice"
        )
    )


def _claim_and_exit_worker(db_path: str, invocation_id: str, started, queue) -> None:
    """Simulate a process that dies after claiming but before finishing."""
    store = SqliteInvocationStore(db_path)
    result = store.claim(
        invocation_id=invocation_id,
        principal_id="local:operator",
        idempotency_key="crash-key",
        action_key="test/action",
        fingerprint=TEST_FINGERPRINT,
        lease_seconds=-1,
    )
    queue.put(result.kind)
    started.set()


def _join_all(processes, queue):
    results = []
    for process in processes:
        process.join(timeout=30)
        assert process.exitcode == 0, f"worker failed with {process.exitcode}"
    while not queue.empty():
        results.append(queue.get())
    return results


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def test_sqlite_uses_wal_and_busy_timeout(tmp_path):
    db_path = SqliteInvocationStore(tmp_path / "invocations.sqlite3").db_path
    with sqlite3.connect(db_path, timeout=15) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] >= 1000


def test_concurrent_claim_from_separate_processes(tmp_path):
    db_path = str(tmp_path / "invocations.sqlite3")
    SqliteInvocationStore(db_path)
    context = mp.get_context("spawn")
    queue = context.Queue()
    processes = [
        context.Process(
            target=_claim_worker,
            args=(db_path, "shared-key", f"proc-{index}", queue),
        )
        for index in range(6)
    ]
    for process in processes:
        process.start()
    results = _join_all(processes, queue)

    assert len(results) == 6
    assert sum(item["kind"] == "claimed" for item in results) == 1
    assert all(item["kind"] in {"claimed", "in_progress"} for item in results)
    owners = {item["owner"] for item in results if item["kind"] == "claimed"}
    assert len(owners) == 1
    assert all(
        item["owner"] is None for item in results if item["kind"] != "claimed"
    )


def test_heartbeat_and_recovery_race_keeps_interrupted_state(tmp_path):
    db_path = str(tmp_path / "invocations.sqlite3")
    store = SqliteInvocationStore(db_path)
    claim = store.claim(
        invocation_id="racing",
        principal_id="local:operator",
        idempotency_key="race-key",
        action_key="test/action",
        fingerprint="fp",
        lease_seconds=30,
    )
    assert claim.owner_id
    context = mp.get_context("spawn")
    queue = context.Queue()
    started = context.Event()
    process = context.Process(
        target=_heartbeat_worker,
        args=(db_path, "racing", claim.owner_id, started, queue),
    )
    process.start()
    assert started.wait(timeout=10)
    # A future "now" simulates the lease expiring while the worker is alive.
    recovered = store.recover_stale(now=datetime.now(UTC) + timedelta(seconds=60))
    results = _join_all([process], queue)

    assert [record.invocation_id for record in recovered] == ["racing"]
    payload = results[0]
    assert False in payload["heartbeats"]
    assert payload["finish"] is False
    row = store.get("racing")
    assert row is not None and row.status == "interrupted"
    assert any(event["event"] == "invocation_interrupted" for event in store.events("racing"))


def test_concurrent_approval_consumption_from_separate_processes(tmp_path):
    db_path = tmp_path / "workspace.sqlite3"
    store = WorkspaceStore(str(db_path))
    authority = ApprovalAuthority(store)
    params = {"target": "provider"}
    fingerprint = action_fingerprint("provider", "update", params)
    approval = authority.request(
        action_key="provider/update",
        fingerprint=fingerprint,
        risk_level=3,
        details={"target": "provider"},
        requested_by="alice",
        principal_id="alice",
        tenant_id="local",
    )
    authority.approve(approval["id"])

    context = mp.get_context("spawn")
    queue = context.Queue()
    processes = [
        context.Process(
            target=_consume_worker,
            args=(str(db_path), approval["id"], fingerprint, f"inv-{index}", queue),
        )
        for index in range(6)
    ]
    for process in processes:
        process.start()
    outcomes = _join_all(processes, queue)

    assert sum(bool(item) for item in outcomes) == 1
    assert store.get_action_approval(approval["id"])["status"] == "consumed"


def test_process_restart_and_interrupted_invocation_is_not_reexecuted(tmp_path):
    db_path = str(tmp_path / "invocations.sqlite3")
    SqliteInvocationStore(db_path)
    context = mp.get_context("spawn")
    queue = context.Queue()
    started = context.Event()
    process = context.Process(
        target=_claim_and_exit_worker,
        args=(db_path, "crashed", started, queue),
    )
    process.start()
    assert started.wait(timeout=10)
    assert _join_all([process], queue) == ["claimed"]

    store = SqliteInvocationStore(db_path)
    recovered = store.recover_stale()
    assert [record.invocation_id for record in recovered] == ["crashed"]

    service = InvocationService(store=store, workspace_root=tmp_path)
    calls = []

    def must_not_run(_request):
        calls.append(1)
        return {"success": True}

    service.register(
        ActionManifest(action_type="test", action_name="action"),
        must_not_run,
    )
    result = asyncio.run(
        service.invoke(
            InvocationRequest(
                principal=Principal(principal_id="operator", workspace_root=tmp_path),
                action_type="test",
                action_name="action",
                params={},
                idempotency_key="crash-key",
            )
        )
    )

    assert result.status is InvocationStatus.INTERRUPTED
    assert result.success is False
    assert calls == []
