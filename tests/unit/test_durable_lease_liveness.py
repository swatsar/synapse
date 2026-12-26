"""Durable lease liveness and restart reconciliation.

These tests pin the behaviour that keeps a long-running task from losing its
lease and prevents a crashed ``running`` task from appearing to run forever.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from synapse.api.app import _keep_lease_alive
from synapse.runtime.container import RuntimeContainer
from synapse.work import Run, Task, WorkEngine, WorkStatus


@pytest.mark.asyncio
async def test_heartbeat_renews_a_running_task():
    engine = WorkEngine()
    task = await engine.create_task(Task(title="long task"))
    lease = await engine.checkout(task.id, "worker", lease_seconds=60)
    assert lease is not None
    await engine.transition_task(task.id, WorkStatus.RUNNING)

    before = (await engine.get_task(task.id))["lease_expires"]
    assert await engine.heartbeat(lease, lease_seconds=120) is True
    after = (await engine.get_task(task.id))["lease_expires"]

    assert after > before
    assert after > datetime.now(UTC).isoformat()
    await engine.close()


@pytest.mark.asyncio
async def test_recovery_after_restart_requeues_leased_and_fails_running():
    engine = WorkEngine()
    leased = await engine.create_task(Task(title="queued again"))
    running = await engine.create_task(Task(title="interrupted"))
    assert await engine.checkout(leased.id, "a", lease_seconds=0) is not None
    assert await engine.checkout(running.id, "b", lease_seconds=0) is not None
    await engine.transition_task(running.id, WorkStatus.RUNNING)
    run = await engine.create_run(Run(task_id=running.id))
    await engine.transition_run(run.id, WorkStatus.RUNNING)

    recovered = await engine.recover_after_restart()

    assert recovered == {"requeued": 1, "failed": 1}
    requeued_task = await engine.get_task(leased.id)
    failed_task = await engine.get_task(running.id)
    failed_run = await engine.get_run(run.id)
    assert requeued_task["status"] == WorkStatus.QUEUED.value
    assert requeued_task["lease_owner"] is None
    assert failed_task["status"] == WorkStatus.FAILED.value
    assert failed_task["lease_token"] is None
    assert failed_run["status"] == WorkStatus.FAILED.value

    events = await engine.list_events(running.id)
    assert events[-1]["reason"].startswith("restart-recovery:")
    await engine.close()


@pytest.mark.asyncio
async def test_legacy_recover_expired_leases_wrapper_returns_requeued_count():
    engine = WorkEngine()
    task = await engine.create_task(Task(title="expired lease"))
    lease = await engine.checkout(task.id, "worker", lease_seconds=0)
    assert lease is not None

    assert await engine.recover_expired_leases() == 1
    assert (await engine.get_task(task.id))["status"] == WorkStatus.QUEUED.value
    await engine.close()


@pytest.mark.asyncio
async def test_recovery_leaves_an_active_lease_alone():
    engine = WorkEngine()
    task = await engine.create_task(Task(title="still alive"))
    lease = await engine.checkout(task.id, "worker", lease_seconds=60)
    assert lease is not None

    recovered = await engine.recover_after_restart()

    assert recovered == {"requeued": 0, "failed": 0}
    assert (await engine.get_task(task.id))["status"] == WorkStatus.LEASED.value
    await engine.close()


@pytest.mark.asyncio
async def test_lease_heartbeat_stops_when_the_lease_is_lost():
    calls = 0

    async def heartbeat(_lease):
        nonlocal calls
        calls += 1
        return calls < 2

    engine = SimpleNamespace(heartbeat=heartbeat)
    lease = SimpleNamespace(task_id="task-1", owner_id="worker", token="token")

    await asyncio.wait_for(
        _keep_lease_alive(engine, lease, interval=0.01), timeout=1.0,
    )

    assert calls == 2


@pytest.mark.asyncio
async def test_container_start_reconciles_interrupted_work(tmp_path):
    class _WorkEngine:
        def __init__(self):
            self.calls = 0

        async def recover_after_restart(self):
            self.calls += 1
            return {"requeued": 1, "failed": 2}

        async def close(self):
            return None

    work_engine = _WorkEngine()
    inert = SimpleNamespace()
    container = RuntimeContainer(
        workspace_root=tmp_path,
        workspace_store=SimpleNamespace(close=lambda: None),
        provider_registry=inert,
        omnirouter=inert,
        skill_library=inert,
        dynamic_skill_registry=inert,
        memory_vault=inert,
        benchmark_harness=inert,
        codex_engine=inert,
        browser_controller=inert,
        worker_backend=inert,
        work_engine=work_engine,
    )

    await container.start()

    assert work_engine.calls == 1
    await container.stop()
