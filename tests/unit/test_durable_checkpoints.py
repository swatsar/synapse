"""Durable checkpoints and their linkage to durable tasks/runs."""

from __future__ import annotations

import json
import sqlite3
import uuid

import pytest

from synapse.core.checkpoint import CheckpointManager
from synapse.core.checkpoint_store import SqliteCheckpointStore
from synapse.core.rollback import RollbackManager
from synapse.work import Task, WorkEngine


def _store(db_path) -> SqliteCheckpointStore:
    return SqliteCheckpointStore(db_path)


def test_checkpoint_survives_a_new_manager_instance(tmp_path):
    """A restart creates a new manager; its checkpoints must still be usable."""
    db_path = tmp_path / "checkpoints.sqlite3"
    first = CheckpointManager(store=_store(db_path))
    created = first.create_checkpoint(
        {"files": ["notes.txt"]}, agent_id="orchestrator",
        session_id="plan-1", task_id="task-1", run_id="run-1",
    )

    second = CheckpointManager(store=_store(db_path))
    loaded = second.get_checkpoint(created.checkpoint_id)

    assert loaded is not None
    assert loaded.task_id == "task-1"
    assert loaded.run_id == "run-1"
    assert loaded.session_id == "plan-1"
    assert loaded.state == {"files": ["notes.txt"]}
    assert loaded.verify_integrity() is True
    assert second.restore(created.checkpoint_id) == {"files": ["notes.txt"]}


def test_updated_state_is_durable_and_restore_is_persisted(tmp_path):
    db_path = tmp_path / "checkpoints.sqlite3"
    first = CheckpointManager(store=_store(db_path))
    created = first.create_checkpoint({"value": 1})
    assert first.update_state(created.id, {"value": 2}) is True

    second = CheckpointManager(store=_store(db_path))
    assert second.get_state(created.id) == {"value": 2}
    assert second.restore(created.id) == {"value": 1}

    # A rollback must also survive a restart, not only the original write.
    third = CheckpointManager(store=_store(db_path))
    assert third.get_state(created.id) == {"value": 1}
    assert third.get_checkpoint(created.id).verify_integrity() is True


@pytest.mark.asyncio
async def test_rollback_manager_restores_a_checkpoint_after_restart(tmp_path):
    db_path = tmp_path / "checkpoints.sqlite3"
    first = CheckpointManager(store=_store(db_path))
    created = first.create_checkpoint(
        {"value": 1}, agent_id="default", task_id="task-1",
    )
    assert first.update_state(created.id, {"value": 2}) is True

    reopened = CheckpointManager(store=_store(db_path))
    rollback = RollbackManager(checkpoint_manager=reopened)
    result = await rollback.execute_rollback(created.checkpoint_id, "default")

    assert result.success is True
    assert result.rolled_back_state == {"value": 1}
    assert reopened.get_state(created.id) == {"value": 1}


def test_tampered_state_is_rejected_by_restore(tmp_path):
    db_path = tmp_path / "checkpoints.sqlite3"
    manager = CheckpointManager(store=_store(db_path))
    created = manager.create_checkpoint({"trusted": True})
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "UPDATE checkpoints SET state_json=? WHERE checkpoint_id=?",
            (json.dumps({"trusted": False}), created.checkpoint_id),
        )

    reopened = CheckpointManager(store=_store(db_path))
    loaded = reopened.get_checkpoint(created.checkpoint_id)

    assert loaded is not None
    assert loaded.verify_integrity() is False
    assert reopened.restore(created.checkpoint_id) is None


def test_create_checkpoint_does_not_hide_a_store_failure():
    class RejectingStore:
        def save(self, *_args, **_kwargs):
            raise OSError("disk full")

        def load(self, _checkpoint_id):
            return None

    manager = CheckpointManager(store=RejectingStore())

    with pytest.raises(OSError):
        manager.create_checkpoint({"value": 1})

    # Nothing may remain visible in memory after the durable write failed.
    assert manager._checkpoints == {}
    assert manager.get_checkpoint(uuid.uuid4()) is None


def test_delete_removes_the_durable_record(tmp_path):
    db_path = tmp_path / "checkpoints.sqlite3"
    manager = CheckpointManager(store=_store(db_path))
    created = manager.create_checkpoint({"value": 1})

    assert manager.delete_checkpoint(created.id) is True
    assert CheckpointManager(store=_store(db_path)).get_checkpoint(created.id) is None
    assert manager.delete_checkpoint(created.id) is False


@pytest.mark.asyncio
async def test_work_engine_attaches_checkpoint_and_survives_reopen(tmp_path):
    db_path = tmp_path / "work.sqlite3"
    engine = WorkEngine(db_path)
    task = await engine.create_task(Task(title="high risk"))
    assert await engine.attach_checkpoint(task.id, "checkpoint-1") is True
    assert (await engine.get_task(task.id))["checkpoint_id"] == "checkpoint-1"
    await engine.close()

    reopened = WorkEngine(db_path)
    assert (await reopened.get_task(task.id))["checkpoint_id"] == "checkpoint-1"
    await reopened.close()


@pytest.mark.asyncio
async def test_work_engine_migrates_an_old_task_table(tmp_path):
    """Existing work databases predate checkpoint linkage and must be migrated."""
    db_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE tasks(
                id TEXT PRIMARY KEY, project_id TEXT, title TEXT NOT NULL,
                description TEXT NOT NULL, status TEXT NOT NULL,
                priority INTEGER NOT NULL, exclusive INTEGER NOT NULL,
                budget_id TEXT, version INTEGER NOT NULL, lease_owner TEXT,
                lease_token TEXT, lease_expires TEXT, created_at TEXT NOT NULL
            );
            INSERT INTO tasks VALUES(
                'legacy-task', NULL, 'old', 'old', 'queued', 0, 1, NULL, 0,
                NULL, NULL, NULL, '2026-01-01T00:00:00+00:00'
            );
            """
        )

    engine = WorkEngine(db_path)
    assert await engine.attach_checkpoint("legacy-task", "checkpoint-1") is True
    stored = await engine.get_task("legacy-task")
    assert stored["checkpoint_id"] == "checkpoint-1"
    await engine.close()
