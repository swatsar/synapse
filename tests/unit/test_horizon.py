"""Unit tests for durable long-horizon coding/computer plan coordination."""

from __future__ import annotations

import pytest

from synapse.cognition import (
    CognitionScope,
    CognitionValidationError,
)
from synapse.horizon import (
    HorizonConflict,
    HorizonNotFound,
    action_catalog,
    normalize_step,
    suggest_steps,
)
from synapse.horizon.store import HorizonStore

pytestmark = pytest.mark.unit


def _scope(tmp_path, *, tenant: str = "tenant-a", user: str = "user-1"):
    return CognitionScope(
        tenant_id=tenant,
        workspace_id=str((tmp_path / "workspace").resolve()),
        user_id=user,
    )


def _steps():
    return [
        {"action_type": "computer", "action_name": "inspect"},
        {
            "step_id": "open",
            "action_type": "browser",
            "action_name": "navigate",
            "params": {"action": "navigate", "url": "https://example.com"},
        },
        {
            "step_id": "verify",
            "action_type": "code",
            "action_name": "verify_fix",
            "params": {"task_id": "code-task-1"},
        },
    ]


def test_action_catalog_normalization_and_suggested_steps():
    catalog = action_catalog()
    by_key = {(item["action_type"], item["action_name"]): item for item in catalog}
    assert len(catalog) >= 15
    assert by_key[("computer", "inspect")]["risk_level"] == 1
    assert by_key[("browser", "click")]["requires_approval"] is True
    assert by_key[("code", "run_tests")]["risk_level"] == 3
    assert by_key[("code", "run_tests")]["requires_approval"] is True

    step = normalize_step(
        {"action_type": "browser", "action_name": "click", "params": {"selector": "#go"}},
        0,
    )
    assert step["risk_level"] == 3 and step["requires_approval"] is True
    assert step["required_capabilities"] == ("browser:navigate", "browser:automation")
    low_risk = normalize_step(
        {
            "action_type": "browser",
            "action_name": "click",
            "risk_level": 1,
            "params": {"selector": "#go"},
        },
        0,
    )
    assert low_risk["risk_level"] == 3

    with pytest.raises(CognitionValidationError, match="unsupported horizon action"):
        normalize_step({"action_type": "fs", "action_name": "delete"}, 0)
    with pytest.raises(CognitionValidationError, match="secret"):
        normalize_step(
            {
                "action_type": "browser",
                "action_name": "fill",
                "params": {"selector": "#x", "api_key": "hidden"},
            },
            0,
        )

    steps = suggest_steps(
        "Fix the checkout UI at https://example.com/cart",
        analysis_id="analysis-1",
        task_id="task-1",
        project_id="proj-1",
    )
    assert [(s["action_type"], s["action_name"]) for s in steps] == [
        ("computer", "inspect"),
        ("browser", "navigate"),
        ("browser", "screenshot"),
        ("browser", "scrape"),
        ("code", "plan_fix"),
        ("code", "status"),
        ("code", "status_list"),
    ]
    assert steps[1]["params"]["url"] == "https://example.com/cart"
    assert [s["action_type"] for s in suggest_steps("Refactor module")] == ["computer"]


def test_horizon_session_lifecycle_retry_pause_and_completion(tmp_path):
    scope = _scope(tmp_path)
    other = _scope(tmp_path, tenant="tenant-b")
    store = HorizonStore(tmp_path / "horizon.sqlite3")
    created = store.create_session(
        scope,
        title="Fix browser checkout bug",
        objective="Inspect the page and verify the coding fix",
        steps=_steps(),
        acceptance_criteria=["tests pass"],
        max_attempts=2,
        created_by_kind="principal",
        created_by_id="operator-1",
    )
    session_id = created["session"]["session_id"]
    assert created["session"]["status"] == "active"
    assert created["progress"]["total_steps"] == 3
    assert created["next_step"]["gated_action"]["action_type"] == "computer"
    assert created["next_step"]["gated_action"]["action_name"] == "inspect"
    assert store.get_session(other, session_id) is None
    assert store.list_sessions(other)[0] == []

    recorded = store.record_step(
        scope,
        session_id,
        "stp_01",
        status="completed",
        result={"os": "windows"},
        invocation_receipt={"invocation_id": "inv-1", "success": True},
        actor_id="agent-1",
    )
    assert recorded["progress"]["completed_steps"] == 1
    assert recorded["progress"]["steps_used"] == 1
    assert recorded["next_step"]["step"]["step_id"] == "open"
    assert recorded["next_step"]["gated_action"]["params"]["url"] == "https://example.com"

    paused = store.update_session_status(scope, session_id, "pause", note="wait")
    assert paused["session"]["status"] == "paused"
    assert paused["next_step"] is None
    with pytest.raises(HorizonConflict, match="paused"):
        store.record_step(scope, session_id, "open", status="completed", result={})
    resumed = store.update_session_status(scope, session_id, "resume")
    assert resumed["session"]["status"] == "active"
    assert resumed["next_step"]["step"]["step_id"] == "open"

    failed = store.record_step(
        scope,
        session_id,
        "open",
        status="failed",
        error="browser blocked",
    )
    assert failed["session"]["status"] == "blocked"
    assert failed["progress"]["failed_steps"] == 1
    assert failed["next_step"] is None
    with pytest.raises(HorizonConflict, match="blocked"):
        store.record_step(scope, session_id, "open", status="completed", result={})
    retried = store.retry_step(scope, session_id, "open", note="operator retry")
    assert retried["session"]["status"] == "active"
    assert retried["next_step"]["step"]["step_id"] == "open"
    assert retried["next_step"]["step"]["status"] == "pending"
    assert retried["next_step"]["step"]["attempts"] == 1

    done_browser = store.record_step(
        scope, session_id, "open", status="completed", result={"title": "Cart"}
    )
    assert done_browser["next_step"]["step"]["step_id"] == "verify"
    completed = store.record_step(
        scope, session_id, "verify", status="skipped", result={"reason": "not needed"}
    )
    assert completed["session"]["status"] == "completed"
    assert completed["progress"]["percent_complete"] == 100.0
    with pytest.raises(HorizonConflict, match="completed"):
        store.update_session_status(scope, session_id, "cancel")
    with pytest.raises(HorizonNotFound):
        store.record_step(scope, "hz_missing", "stp_01", status="completed")
    events = store.list_events(scope, session_id)
    assert [event["event_type"] for event in events][:2] == [
        "session_created",
        "step_recorded",
    ]
    assert {event["event_type"] for event in events} >= {
        "session_created",
        "step_recorded",
        "session_paused",
        "session_resumed",
        "step_retried",
        "session_completed",
    }
    store.close()


def test_horizon_budget_checkpoint_resume_and_validation(tmp_path):
    scope = _scope(tmp_path)
    db_path = tmp_path / "horizon.sqlite3"
    store = HorizonStore(db_path)
    created = store.create_session(
        scope,
        title="Budgeted coding task",
        objective="Run one step only",
        steps=[{"step_id": "one", "action_type": "code", "action_name": "verify_fix"}],
        max_steps=1,
        max_attempts=2,
    )
    session_id = created["session"]["session_id"]
    failed = store.record_step(scope, session_id, "one", status="failed", error="tests failed")
    assert failed["session"]["status"] == "blocked"
    assert failed["progress"]["steps_used"] == 1
    with pytest.raises(HorizonConflict, match="budget"):
        store.retry_step(scope, session_id, "one")

    second = store.create_session(
        scope,
        title="Checkpointed coding task",
        objective="Persist durable state",
        steps=_steps(),
    )
    second_id = second["session"]["session_id"]
    store.record_step(scope, second_id, "stp_01", status="completed", result={"ok": True})
    checkpoint = store.record_checkpoint(
        scope,
        second_id,
        note="after inspect",
        state={"decisions": ["use gated browser"], "tests": []},
    )
    assert checkpoint["checkpoint_id"].startswith("hzcp_")
    assert len(checkpoint["content_hash"]) == 64
    checkpoints = store.list_checkpoints(scope, second_id)
    assert len(checkpoints) == 1
    assert checkpoints[0]["state"]["decisions"] == ["use gated browser"]
    resumed = store.resume_info(scope, second_id)
    assert resumed["resumed"] is True
    assert resumed["progress"]["completed_steps"] == 1
    assert resumed["next_step"]["step"]["step_id"] == "open"
    assert resumed["latest_checkpoint"]["checkpoint_id"] == checkpoint["checkpoint_id"]
    assert resumed["checkpoints_count"] == 1
    assert "no work" not in resumed["note"]
    assert "gated" in resumed["note"]
    store.close()

    reopened = HorizonStore(db_path)
    restored = reopened.get_session(scope, second_id)
    assert restored is not None
    assert restored["progress"]["completed_steps"] == 1
    assert (
        reopened.list_checkpoints(scope, second_id)[0]["checkpoint_id"]
        == checkpoint["checkpoint_id"]
    )
    with pytest.raises(CognitionValidationError, match="secret"):
        reopened.create_session(
            scope,
            title="bad",
            objective="bad",
            steps=_steps(),
            metadata={"api_key": "hidden"},
        )
    with pytest.raises(CognitionValidationError, match="duplicate"):
        reopened.create_session(
            scope,
            title="bad",
            objective="bad",
            steps=[
                {"step_id": "dup", "action_type": "computer", "action_name": "inspect"},
                {"step_id": "dup", "action_type": "computer", "action_name": "inspect"},
            ],
        )
    with pytest.raises(CognitionValidationError, match="step"):
        reopened.create_session(scope, title="bad", objective="bad", steps=[])
    with pytest.raises(CognitionValidationError, match="max_steps"):
        reopened.create_session(
            scope,
            title="bad",
            objective="bad",
            steps=_steps(),
            max_steps=1,
        )
    reopened.close()
