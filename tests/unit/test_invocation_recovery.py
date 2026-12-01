"""Durable invocation recovery: ownership, leases and indeterminate outcomes.

These tests use the real SQLite ledger and the real InvocationService. The only
simulated part is the passage of time / a crashed owner: no external system is
called and no real command is executed.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from synapse.api.invocation_service import InvocationService
from synapse.core.invocation import (
    ActionManifest,
    ExecutionObservation,
    InvocationRequest,
    InvocationStatus,
    Principal,
    action_fingerprint,
)
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.runtime.container import RuntimeContainer


def _claim(store, key, *, lease_seconds=60.0, invocation_id="inv-1", fingerprint="fp"):
    return store.claim(
        invocation_id=invocation_id,
        principal_id="local:operator",
        idempotency_key=key,
        action_key="workspace/write",
        fingerprint=fingerprint,
        lease_seconds=lease_seconds,
    )


def _request(tmp_path, *, key=None, invocation_id=None, params=None):
    return InvocationRequest(
        principal=Principal(
            principal_id="operator", workspace_root=tmp_path, capabilities=()
        ),
        action_type="workspace",
        action_name="write",
        params=params or {"file": "a.txt"},
        idempotency_key=key,
        invocation_id=invocation_id or "service-inv",
    )


# ---------------------------------------------------------------------------
# Ledger ownership
# ---------------------------------------------------------------------------


def test_claim_records_owner_lease_and_heartbeat(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")

    claim = _claim(store, "key-1")
    record = store.get("inv-1")

    assert claim.kind == "claimed"
    assert claim.owner_id
    assert record is not None
    assert record.status == "running"
    assert record.owner_id == claim.owner_id
    assert record.lease_expires_at
    assert record.heartbeat_at


def test_heartbeat_only_renews_the_current_owner(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    claim = _claim(store, "key-1")
    before = store.get("inv-1")

    assert store.heartbeat("inv-1", "another-owner") is False
    assert store.heartbeat("inv-1", claim.owner_id, lease_seconds=120) is True

    after = store.get("inv-1")
    assert after is not None
    assert after.lease_expires_at > before.lease_expires_at
    assert after.heartbeat_at >= before.heartbeat_at


def test_finish_requires_the_current_owner(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    claim = _claim(store, "key-1")

    assert store.finish("inv-1", status="success", owner_id="intruder") is False
    assert store.get("inv-1").status == "running"

    assert store.finish(
        "inv-1", status="success", result={"done": True}, owner_id=claim.owner_id
    ) is True
    stored = store.get("inv-1")
    assert stored.status == "success"
    assert stored.result() == {"done": True}


def test_legacy_rows_without_a_lease_are_treated_as_stale(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    _claim(store, "legacy-key")
    with store._connect() as db:  # simulate a pre-migration hanging row
        db.execute(
            "UPDATE invocations SET lease_expires_at=NULL, heartbeat_at=NULL "
            "WHERE invocation_id='inv-1'"
        )

    recovered = store.recover_stale()

    assert [record.invocation_id for record in recovered] == ["inv-1"]
    stored = store.get("inv-1")
    assert stored.status == "interrupted"
    assert "manual reconciliation" in stored.error
    assert stored.owner_id is not None  # kept for investigation
    events = [item["event"] for item in store.events("inv-1")]
    assert "invocation_interrupted" in events


def test_stale_lease_is_not_retried_or_marked_failed(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    _claim(store, "crashed", lease_seconds=-1)

    recovered = store.recover_stale()
    assert len(recovered) == 1
    assert recovered[0].status == "interrupted"
    assert recovered[0].error
    assert "manual reconciliation" in recovered[0].error


def test_live_lease_is_not_recovered(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    _claim(store, "live", lease_seconds=3600)

    assert store.recover_stale() == []
    assert store.get("inv-1").status == "running"


def test_claim_detects_a_stale_lease_even_without_a_periodic_sweep(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    _claim(store, "same-key", lease_seconds=-1)

    second = _claim(store, "same-key", invocation_id="inv-2")

    assert second.kind == "interrupted"
    assert store.get("inv-1").status == "interrupted"
    assert store.get("inv-2") is None


@pytest.mark.asyncio
async def test_concurrent_claims_only_one_owner_wins(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")

    results = await asyncio.gather(
        *(
            asyncio.to_thread(
                store.claim,
                invocation_id=f"inv-{index}",
                principal_id="local:operator",
                idempotency_key="racy-key",
                action_key="workspace/write",
                fingerprint="fp",
                lease_seconds=60,
            )
            for index in range(8)
        )
    )

    assert sum(result.kind == "claimed" for result in results) == 1
    assert all(
        result.kind in {"claimed", "in_progress"} for result in results
    )
    assert len({result.owner_id for result in results if result.owner_id}) == 1


# ---------------------------------------------------------------------------
# Service-level recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retry_after_recovery_reports_interrupted_without_executing(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    service = InvocationService(store=store, workspace_root=tmp_path)
    params = {"file": "a.txt"}
    fingerprint = action_fingerprint("workspace", "write", params)
    claim = _claim(
        store, "idempotent-key", lease_seconds=-1, fingerprint=fingerprint
    )
    store.recover_stale()
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        return {"success": True}

    service.register(ActionManifest(action_type="workspace", action_name="write"), handler)

    result = await service.invoke(_request(tmp_path, key="idempotent-key", params=params))

    assert result.status is InvocationStatus.INTERRUPTED
    assert result.success is False
    assert result.duplicate is False
    assert calls == 0
    assert store.get("inv-1").status == "interrupted"
    assert claim.owner_id


@pytest.mark.asyncio
async def test_heartbeat_keeps_a_long_execution_alive(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    heartbeat_calls = {"count": 0}
    original = store.heartbeat

    def counting_heartbeat(*args, **kwargs):
        heartbeat_calls["count"] += 1
        return original(*args, **kwargs)

    store.heartbeat = counting_heartbeat  # type: ignore[assignment]
    service = InvocationService(
        store=store, workspace_root=tmp_path, lease_seconds=0.3
    )
    release = asyncio.Event()

    async def slow_handler(_request):
        await release.wait()
        return {"success": True}

    service.register(
        ActionManifest(action_type="workspace", action_name="write"), slow_handler
    )
    task = asyncio.create_task(
        service.invoke(_request(tmp_path, key="heartbeat-key", invocation_id="hb-inv"))
    )
    try:
        for _ in range(40):  # wait up to 1s for the first heartbeat tick
            if heartbeat_calls["count"] >= 1:
                break
            await asyncio.sleep(0.025)
        assert heartbeat_calls["count"] >= 1
        assert store.get("hb-inv").status == "running"
    finally:
        release.set()
    result = await task

    assert result.success is True
    assert store.get("hb-inv").status == "success"
    assert "invocation_lease_lost" not in [
        event["event"] for event in store.events("hb-inv")
    ]


@pytest.mark.asyncio
async def test_late_result_after_lease_revocation_is_not_a_durable_success(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    service = InvocationService(store=store, workspace_root=tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_handler(_request):
        started.set()
        await release.wait()
        return {"success": True}

    service.register(
        ActionManifest(action_type="workspace", action_name="write"), slow_handler
    )
    task = asyncio.create_task(
        service.invoke(_request(tmp_path, key="late-key", invocation_id="late-inv"))
    )
    await started.wait()

    recovered = store.recover_stale(now=datetime.now(UTC) + timedelta(seconds=120))
    assert [record.invocation_id for record in recovered] == ["late-inv"]

    release.set()
    result = await task

    assert result.status is InvocationStatus.INTERRUPTED
    assert result.success is False
    stored = store.get("late-inv")
    assert stored.status == "interrupted"
    assert stored.result() is None
    events = [event["event"] for event in store.events("late-inv")]
    assert "invocation_interrupted" in events
    assert "late_result_ignored" in events


class LocalOperationStore:
    """Controlled local adapter: an in-memory external side-effect registry."""

    def __init__(self):
        self.state: dict[str, dict] = {}

    def apply(self, invocation_id: str) -> None:
        self.state[invocation_id] = {"success": True, "operation": "local-write"}

    def observer(self, receipt):
        observed = self.state.get(receipt.invocation_id)
        if observed is None:
            return ExecutionObservation(
                invocation_id=receipt.invocation_id,
                verification_status="unverifiable",
                confidence=0.0,
                evidence={"source": "local-adapter", "found": False},
            )
        return ExecutionObservation(
            invocation_id=receipt.invocation_id,
            observed_external_state=observed,
            evidence={"source": "local-adapter", "found": True},
            verification_status="verified",
            confidence=0.95,
        )


@pytest.mark.asyncio
async def test_reconciliation_confirms_a_verifiable_external_effect(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    service = InvocationService(store=store, workspace_root=tmp_path)
    external = LocalOperationStore()
    claim = _claim(store, "reconcile-key", lease_seconds=-1)
    # Crash after the external effect but before the result was persisted.
    external.apply("inv-1")
    store.recover_stale()
    service.register_observer("workspace/write", external.observer)

    def must_not_run(_request):
        raise AssertionError("reconciliation must never re-execute the action")

    service.register(ActionManifest(action_type="workspace", action_name="write"), must_not_run)

    decision = await service.reconcile("inv-1")

    assert decision is not None
    assert decision.decision == "confirmed_success"
    assert decision.manual_review_required is False
    assert store.get("inv-1").status == "success"
    assert store.get("inv-1").result()["reconciled"] is True
    assert len(store.observations("inv-1")) == 1
    assert claim.owner_id  # evidence owner retained


@pytest.mark.asyncio
async def test_reconciliation_keeps_indeterminate_state_without_evidence(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    service = InvocationService(store=store, workspace_root=tmp_path)
    external = LocalOperationStore()
    _claim(store, "unknown-key", lease_seconds=-1)
    store.recover_stale()

    without_observer = await service.reconcile("inv-1")
    assert without_observer is not None
    assert without_observer.decision == "needs_manual"
    assert without_observer.manual_review_required is True

    service.register_observer("workspace/write", external.observer)
    with_observer = await service.reconcile("inv-1")
    assert with_observer.decision == "needs_manual"
    assert with_observer.verification_status == "unverifiable"
    assert store.get("inv-1").status == "interrupted"
    assert len(store.observations("inv-1")) == 2


@pytest.mark.asyncio
async def test_late_result_cannot_overwrite_a_reconciled_row(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    claim = _claim(store, "late-reconcile", lease_seconds=-1)
    store.recover_stale()

    assert store.apply_reconciliation(
        "inv-1", status="success", result={"reconciled": True}
    ) is True
    assert store.finish(
        "inv-1", status="failed", owner_id=claim.owner_id, error="late failure"
    ) is False
    assert store.get("inv-1").status == "success"


@pytest.mark.asyncio
async def test_container_startup_recovery_marks_stale_invocations(tmp_path):
    store = SqliteInvocationStore(tmp_path / "invocations.sqlite3")
    service = InvocationService(store=store, workspace_root=tmp_path)
    container = RuntimeContainer(workspace_root=tmp_path, invocation_service=service)
    claim = _claim(store, "restart-key", lease_seconds=-1)

    recovered = await container.recover_invocations()

    assert any(item["invocation_id"] == "inv-1" for item in recovered)
    assert all(item["reconciliation_required"] is True for item in recovered)
    assert store.get("inv-1").status == "interrupted"
    assert claim.kind == "claimed"
