"""Durable agent task-board (tasker) unit tests."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from synapse.taskboard import (
    TaskBoardConflict,
    TaskBoardError,
    TaskBoardNotFound,
    TaskBoardStatus,
    TaskBoardStore,
    TaskScope,
)

pytestmark = pytest.mark.unit


def _scope(tmp_path: Path, tenant: str = "tenant-a", board: str = "default") -> TaskScope:
    return TaskScope(
        tenant_id=tenant,
        workspace_id=str((tmp_path / "workspace").resolve()),
        board_id=board,
    )


def _post(store: TaskBoardStore, scope: TaskScope, **overrides):
    params = {
        "title": "Inspect repository",
        "description": "Read the project and report a grounded summary.",
        "acceptance_criteria": ["file_exists:README.md"],
        "required_capabilities": ["fs:read"],
        "source_kind": "operator",
        "source_id": "operator-1",
        "priority": 7,
    }
    params.update(overrides)
    return store.post_task(scope, **params)


def test_task_lifecycle_claim_submit_accept_messages_and_events(tmp_path):
    scope = _scope(tmp_path)
    store = TaskBoardStore(tmp_path / "taskboard.sqlite3")
    task, created = _post(store, scope)
    assert created is True
    assert task.status is TaskBoardStatus.OPEN
    assert task.acceptance_criteria == ("file_exists:README.md",)
    assert task.required_capabilities == ("fs:read",)

    claimed, lease_token = store.claim_task(
        scope, task.task_id, agent_id="agent-coder", lease_seconds=60
    )
    assert claimed.status is TaskBoardStatus.CLAIMED
    assert claimed.claimed_by == "agent-coder"
    with pytest.raises(TaskBoardConflict):
        store.claim_task(scope, task.task_id, agent_id="agent-other", lease_seconds=60)
    with pytest.raises(TaskBoardConflict):
        store.heartbeat(scope, task.task_id, agent_id="agent-other", lease_token=lease_token)
    renewed = store.heartbeat(scope, task.task_id, agent_id="agent-coder", lease_token=lease_token)
    assert renewed.version > claimed.version

    submitted = store.submit_task(
        scope,
        task.task_id,
        agent_id="agent-coder",
        lease_token=lease_token,
        result_summary="README exists and was read.",
        evidence={"criteria": {"file_exists:README.md": True}},
    )
    assert submitted.status is TaskBoardStatus.SUBMITTED
    assert submitted.result_summary == "README exists and was read."
    assert submitted.lease_expires_at is None

    accepted = store.accept_task(scope, task.task_id, accepted_by="operator-1", note="accepted")
    assert accepted.status is TaskBoardStatus.COMPLETED
    assert accepted.accepted_by == "operator-1"
    assert accepted.accepted_at

    message = store.add_message(
        scope,
        task.task_id,
        sender_kind="agent",
        sender_id="agent-coder",
        message_type="handoff",
        body="Done; evidence attached.",
        metadata={"kind": "note"},
    )
    assert message.message_id.startswith("msg_")
    messages = store.list_messages(scope, task.task_id)
    assert [item.body for item in messages] == ["Done; evidence attached."]

    events = store.list_events(scope, task.task_id)
    assert [event["event_type"] for event in events] == [
        "task_posted",
        "claimed",
        "submitted",
        "accepted",
        "message_added",
    ]
    assert events[0]["actor_id"] == "operator-1"
    assert store.get_task(scope, task.task_id).to_dict()["protocol_version"] == "1.0"
    store.close()


def test_lease_expiry_reopens_task_and_fences_old_token(tmp_path):
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    scope = _scope(tmp_path)
    store = TaskBoardStore(tmp_path / "taskboard.sqlite3", clock=lambda: now[0])
    task, _ = _post(store, scope)
    claimed, old_token = store.claim_task(scope, task.task_id, agent_id="agent-1", lease_seconds=10)
    now[0] = now[0] + timedelta(seconds=11)
    assert store.recover_expired_leases(scope) == 1
    reopened = store.get_task(scope, task.task_id)
    assert reopened is not None
    assert reopened.status is TaskBoardStatus.OPEN
    assert reopened.claimed_by is None
    assert reopened.lease_expires_at is None

    with pytest.raises(TaskBoardConflict):
        store.heartbeat(scope, task.task_id, agent_id="agent-1", lease_token=old_token)
    with pytest.raises(TaskBoardConflict):
        store.submit_task(
            scope,
            task.task_id,
            agent_id="agent-1",
            lease_token=old_token,
            result_summary="late",
        )
    reclaimed, _ = store.claim_task(scope, task.task_id, agent_id="agent-2", lease_seconds=10)
    assert reclaimed.claimed_by == "agent-2"
    assert any(
        event["event_type"] == "lease_expired" for event in store.list_events(scope, task.task_id)
    )
    store.close()


def test_dependencies_parent_external_ref_and_scope_isolation(tmp_path):
    scope = _scope(tmp_path)
    other_tenant = _scope(tmp_path, tenant="tenant-b")
    other_board = _scope(tmp_path, board="other")
    store = TaskBoardStore(tmp_path / "taskboard.sqlite3")
    with pytest.raises(TaskBoardError, match="does not exist"):
        _post(store, scope, depends_on=["tb_missing"])
    with pytest.raises(TaskBoardError, match="does not exist"):
        _post(store, scope, parent_task_id="tb_missing")

    parent, _ = _post(store, scope, title="Parent")
    child, _ = _post(
        store,
        scope,
        title="Child",
        depends_on=[parent.task_id],
        parent_task_id=parent.task_id,
    )
    with pytest.raises(TaskBoardConflict, match="dependencies_not_completed"):
        store.claim_task(scope, child.task_id, agent_id="agent-1")

    _, token = store.claim_task(scope, parent.task_id, agent_id="agent-1")
    store.submit_task(
        scope,
        parent.task_id,
        agent_id="agent-1",
        lease_token=token,
        result_summary="parent done",
    )
    store.accept_task(scope, parent.task_id, accepted_by="operator-1")
    claimed, _ = store.claim_task(scope, child.task_id, agent_id="agent-2")
    assert claimed.claimed_by == "agent-2"

    first, created = _post(store, scope, external_ref="external-42")
    again, created_again = _post(store, scope, title="Different title", external_ref="external-42")
    assert created is True and created_again is False
    assert again.task_id == first.task_id
    assert again.title == first.title
    assert _post(store, other_board, external_ref="external-42")[1] is True
    assert store.get_task(other_tenant, first.task_id) is None
    assert store.list_tasks(other_tenant)[0] == []

    tasks, total = store.list_tasks(scope, status=TaskBoardStatus.OPEN, limit=10)
    assert total == len(tasks)
    assert all(task.status is TaskBoardStatus.OPEN for task in tasks)
    store.close()


def test_validation_secrets_and_rework_rejection(tmp_path):
    scope = _scope(tmp_path)
    store = TaskBoardStore(tmp_path / "taskboard.sqlite3")
    with pytest.raises(TaskBoardError, match="secret"):
        _post(store, scope, metadata={"api_key": "do-not-store"})
    with pytest.raises(TaskBoardError, match="priority"):
        _post(store, scope, priority=101)
    with pytest.raises(TaskBoardError, match="source_kind"):
        _post(store, scope, source_kind="unknown")

    task, _ = _post(store, scope)
    claimed, token = store.claim_task(scope, task.task_id, agent_id="agent-1")
    with pytest.raises(TaskBoardError, match="secret"):
        store.submit_task(
            scope,
            task.task_id,
            agent_id="agent-1",
            lease_token=token,
            result_summary="done",
            evidence={"access_token": "nope"},
        )
    with pytest.raises(TaskBoardConflict):
        store.accept_task(scope, task.task_id, accepted_by="operator-1")

    store.submit_task(
        scope,
        task.task_id,
        agent_id="agent-1",
        lease_token=token,
        result_summary="first attempt",
        evidence={"note": "short"},
    )
    rejected = store.reject_task(
        scope, task.task_id, rejected_by="operator-1", reason="needs tests"
    )
    assert rejected.status is TaskBoardStatus.OPEN
    assert rejected.result_summary is None
    assert rejected.claimed_by is None
    reclaimed, second_token = store.claim_task(scope, task.task_id, agent_id="agent-2")
    assert reclaimed.claimed_by == "agent-2"
    with pytest.raises(TaskBoardConflict):
        store.accept_task(scope, task.task_id, accepted_by="operator-1")
    store.cancel_task(scope, task.task_id, cancelled_by="operator-1", reason="stopped")
    with pytest.raises(TaskBoardConflict):
        store.cancel_task(scope, task.task_id, cancelled_by="operator-1")

    with pytest.raises(TaskBoardNotFound):
        store.add_message(scope, "tb_missing", body="hello")
    with pytest.raises(TaskBoardNotFound):
        store.list_messages(scope, "tb_missing")
    with pytest.raises(TaskBoardError, match="message_type"):
        store.add_message(scope, task.task_id, body="hi", message_type="bogus")
    messages = store.list_messages(scope, task.task_id)
    assert messages == []
    store.close()


def test_concurrent_claims_from_two_connections_have_one_winner(tmp_path):
    scope = _scope(tmp_path)
    db_path = tmp_path / "taskboard.sqlite3"
    setup = TaskBoardStore(db_path)
    task, _ = _post(setup, scope)
    setup.close()

    def claim(agent_id: str):
        store = TaskBoardStore(db_path)
        try:
            return store.claim_task(scope, task.task_id, agent_id=agent_id)[0].claimed_by
        except TaskBoardConflict:
            return None
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim, "agent-a"), pool.submit(claim, "agent-b")]
        winners = [future.result() for future in futures]
    assert sorted(item for item in winners if item) in (["agent-a"], ["agent-b"])
    assert winners.count(None) == 1
