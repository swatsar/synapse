"""Unit tests for the comprehensive learning cycle (growth/learning_cycle)."""

from __future__ import annotations

import pytest

from synapse.cognition import CognitiveMemoryStore, CognitionScope
from synapse.experience import ExperienceRecord, ExperienceStore
from synapse.growth import learning_cycle as learning_module
from synapse.growth.learning_cycle import (
    EXTERNAL_TEACHER,
    GROUNDED_SELF_STUDY,
    LOCAL_MODEL,
    LearningCycle,
    aggregate_examples,
    classify_experience,
    summarize_experiences,
)

pytestmark = pytest.mark.unit


def _record(**overrides) -> ExperienceRecord:
    defaults = {
        "task_id": "task-1",
        "run_id": "run-1",
        "session_id": "session-1",
        "objective": "Explain module boundaries",
        "executor": "orchestrator.handle",
        "provider": "opencode",
        "model": "opencode/teacher",
        "execution_success": True,
        "verifier_passed": True,
        "verifier_status": "passed",
        "eligibility": "eligible",
        "feedback": {
            "training_text": (
                "User: Explain module boundaries\n" "Assistant: Teacher answer about boundaries."
            )
        },
        "provenance": {"source": "http_task"},
        "created_at": "2026-12-25T01:00:00+00:00",
    }
    defaults.update(overrides)
    return ExperienceRecord(**defaults)


def _sample_records() -> list[ExperienceRecord]:
    return [
        _record(),
        _record(
            provider="local_transformers",
            model="local/qwen",
            provenance={"source": "http_task"},
            created_at="2026-12-25T01:01:00+00:00",
        ),
        _record(
            task_id="task-2",
            objective="Write a small parser",
            provider="local_transformers",
            model="local/qwen",
            feedback={
                "training_text": ("User: Write a small parser\n" "Assistant: Local parser answer.")
            },
            created_at="2026-12-25T01:02:00+00:00",
        ),
        _record(
            task_id="task-3",
            objective="What is the single execution gate?",
            provider="documentation",
            model=None,
            provenance={"source": "grounded_self_study"},
            feedback={
                "training_text": (
                    "User: What is the single execution gate?\n"
                    "Assistant: InvocationService is the only gate."
                )
            },
            created_at="2026-12-25T01:03:00+00:00",
        ),
        _record(
            task_id="task-4",
            objective="Summarize release notes",
            provider="local_transformers",
            model="local/qwen",
            verifier_passed=None,
            verifier_status="inconclusive",
            eligibility="ineligible",
            feedback={
                "candidate_training_text": (
                    "User: Summarize release notes\n" "Assistant: Draft answer."
                )
            },
            created_at="2026-12-25T01:04:00+00:00",
        ),
        _record(
            task_id="task-5",
            objective="Fix the wrong answer",
            verifier_passed=False,
            verifier_status="failed",
            eligibility="ineligible",
            feedback={
                "candidate_training_text": (
                    "User: Fix the wrong answer\n" "Assistant: Wrong answer."
                ),
                "human_feedback": {"passed": False, "note": "incorrect"},
            },
            created_at="2026-12-25T01:05:00+00:00",
        ),
        _record(
            task_id="task-6",
            objective="Private user note",
            provider="local_transformers",
            model="local/qwen",
            feedback={"training_text": ("User: Private user note\n" "Assistant: Private answer.")},
            privacy={"allow_training": False},
            created_at="2026-12-25T01:06:00+00:00",
        ),
    ]


def test_classification_scorecard_and_primary_origin():
    records = _sample_records()
    summary = summarize_experiences(records)
    assert summary["records_total"] == 7
    assert summary["unique_examples"] == 6
    assert summary["verified_examples"] == 3
    assert summary["verified_records"] == 4
    assert summary["candidate_examples"] == 1
    assert summary["rejected_examples"] == 1
    assert summary["privacy_blocked_examples"] == 1
    assert summary["verified_by_origin"] == {
        EXTERNAL_TEACHER: 1,
        LOCAL_MODEL: 1,
        GROUNDED_SELF_STUDY: 1,
        "other": 0,
    }
    assert summary["external_teacher_verified"] == 1
    assert summary["local_model_verified"] == 1
    assert summary["grounded_self_study_verified"] == 1
    assert summary["providers"]["opencode"] == {
        "records": 2,
        "verified_records": 1,
    }
    assert summary["providers"]["local_transformers"] == {
        "records": 4,
        "verified_records": 2,
    }
    assert summary["providers"]["documentation"]["verified_records"] == 1
    assert summary["verification_sources"]["acceptance_criteria"] == 5
    assert summary["verification_sources"]["human_rejected"] == 1
    entries = aggregate_examples(records)
    shared = next(
        entry
        for entry in entries.values()
        if entry["objective_preview"] == "Explain module boundaries"
    )
    assert shared["status"] == "verified"
    assert shared["origin"] == EXTERNAL_TEACHER
    assert shared["origins"] == [EXTERNAL_TEACHER, LOCAL_MODEL]
    assert len(shared["sources"]) == 2
    assert shared["reference_experience_id"] == next(
        source["experience_id"]
        for source in shared["sources"]
        if source["origin"] == EXTERNAL_TEACHER
    )
    rejected = next(
        entry for entry in entries.values() if entry["objective_preview"] == "Fix the wrong answer"
    )
    assert rejected["status"] == "rejected"
    assert rejected["reference_experience_id"] is None
    protected = next(
        entry for entry in entries.values() if entry["objective_preview"] == "Private user note"
    )
    assert protected["status"] == "privacy_blocked"
    secret = _record(objective="api_key=abcdef123456", task_id="task-secret")
    classified = classify_experience(secret)
    assert classified["objective_preview"].startswith("[redacted")


def test_sync_ledger_curriculum_and_read_only_when_empty(tmp_path):
    fresh = LearningCycle(tmp_path)
    assert fresh.ledger_snapshot()["examples"] == 0
    assert not fresh.db_path.exists()
    assert fresh.list_examples() == ([], 0)
    assert fresh.list_curricula() == []
    assert fresh.list_practice() == []
    assert fresh.list_events() == []
    fresh.close()

    workspace = tmp_path / "workspace"
    experience = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    for record in _sample_records():
        experience.append(record)
    loop = LearningCycle(workspace)
    try:
        first = loop.sync(experience, actor_kind="principal", actor_id="operator-1")
        assert first["example_rows"] == 6
        assert first["new_examples"] == 6
        assert first["ledger_examples"] == 6
        assert first["verified_examples"] == 3
        second = loop.sync(experience, actor_kind="principal", actor_id="operator-1")
        assert second["new_examples"] == 0
        assert second["updated_examples"] == 6
        examples, total = loop.list_examples(status="verified")
        assert total == 3
        assert {item["origin"] for item in examples} == {
            EXTERNAL_TEACHER,
            LOCAL_MODEL,
            GROUNDED_SELF_STUDY,
        }
        assert all("sources" in item for item in examples)

        small = loop.build_curriculum(experience, max_items=2, actor_id="operator-1")
        assert small["created"] is True
        assert small["item_count"] == 2
        assert small["by_origin"][EXTERNAL_TEACHER] == 1
        assert small["by_origin"][LOCAL_MODEL] == 1
        assert small["by_origin"][GROUNDED_SELF_STUDY] == 0
        assert small["excluded"] == {
            "rejected": 1,
            "privacy_blocked": 1,
            "candidate": 1,
            "ineligible": 0,
            "over_limit": 1,
        }
        assert len(small["content_hash"]) == 64
        assert [item["origin"] for item in small["items"]] == [
            EXTERNAL_TEACHER,
            LOCAL_MODEL,
        ]
        assert all("training_text" not in item for item in small["items"])
        repeat = loop.build_curriculum(experience, max_items=2)
        assert repeat["created"] is False
        assert repeat["curriculum_id"] == small["curriculum_id"]

        full = loop.build_curriculum(experience, max_items=10, actor_id="operator-1")
        assert full["created"] is True
        assert full["item_count"] == 3
        assert full["by_origin"][GROUNDED_SELF_STUDY] == 1
        assert len(loop.list_curricula()) == 2
        event_types = [event["event_type"] for event in loop.list_events()]
        assert "examples_synced" in event_types
        assert "curriculum_built" in event_types
        snapshot = loop.ledger_snapshot()
        assert snapshot["verified_examples"] == 3
        assert snapshot["curricula"] == 2
        assert snapshot["latest_curriculum"]["curriculum_id"] == full["curriculum_id"]
    finally:
        loop.close()
        experience.close()


async def test_local_practice_is_bounded_unverified_and_respects_privacy(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    experience = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    for record in _sample_records():
        experience.append(record)
    loop = LearningCycle(workspace)

    async def exact_runner(prompt: str, max_new_tokens: int) -> str:
        assert max_new_tokens == 128
        if "Explain module boundaries" in prompt:
            return "Teacher answer about boundaries."
        return "unrelated output"

    try:
        first = await loop.practice_local(
            experience,
            limit=2,
            max_new_tokens=128,
            source_origin="external_teacher",
            runner=exact_runner,
            actor_id="operator-1",
        )
        assert first["status"] == "completed"
        assert first["attempted"] == 1
        assert first["completed"] == 1
        assert first["errors"] == 0
        assert first["changes_weights"] is False
        attempt = first["practice"][0]
        assert attempt["origin"] == EXTERNAL_TEACHER
        assert attempt["local_provider"] == "injected_local_runner"
        assert attempt["exact_match"] is True
        assert attempt["token_overlap"] == 1.0
        assert "never" in first["note"]
        history = loop.list_practice()
        assert len(history) == 1
        assert history[0]["status"] == "completed"

        repeat = await loop.practice_local(
            experience,
            limit=2,
            max_new_tokens=128,
            source_origin="external_teacher",
            runner=exact_runner,
        )
        assert repeat["status"] == "no_candidates"
        assert repeat["attempted"] == 0

        general = await loop.practice_local(
            experience,
            limit=5,
            max_new_tokens=128,
            source_origin="any",
            runner=exact_runner,
        )
        assert general["attempted"] == 2
        assert general["completed"] == 2
        assert {item["origin"] for item in general["practice"]} == {
            LOCAL_MODEL,
            GROUNDED_SELF_STUDY,
        }
        assert all(item["exact_match"] is False for item in general["practice"])
        assert len(loop.list_practice(limit=10)) == 3

        monkeypatch.setattr(
            learning_module,
            "resolve_local_model",
            lambda preferred_id=None: (
                None,
                None,
                "no_downloaded_local_model",
            ),
        )
        blocked = await loop.practice_local(
            experience,
            limit=1,
            max_new_tokens=128,
            source_origin="external_teacher",
        )
        assert blocked["status"] == "blocked"
        assert blocked["reason"] == "no_downloaded_local_model"
        assert blocked["attempted"] == 0
        event_types = [event["event_type"] for event in loop.list_events()]
        assert "local_practice_completed" in event_types
        assert "local_practice_blocked" in event_types
    finally:
        loop.close()
        experience.close()


async def test_local_practice_uses_independent_acceptance_criteria(tmp_path):
    workspace = tmp_path / "workspace"
    experience = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    experience.append(
        _record(
            task_id="task-good",
            objective="Good task",
            inputs={"acceptance_criteria": ["output_contains:Teacher answer"]},
            acceptance_criteria=["output_contains:Teacher answer"],
            feedback={
                "training_text": ("User: Good task\nAssistant: Teacher answer about boundaries.")
            },
        )
    )
    experience.append(
        _record(
            task_id="task-bad",
            objective="Bad task",
            inputs={"acceptance_criteria": ["output_contains:REQUIRED"]},
            acceptance_criteria=["output_contains:REQUIRED"],
            feedback={"training_text": "User: Bad task\nAssistant: plain output."},
            created_at="2026-12-25T01:01:00+00:00",
        )
    )
    loop = LearningCycle(workspace)

    async def runner(prompt: str, max_new_tokens: int) -> str:
        if "Good task" in prompt:
            return "Teacher answer about boundaries."
        return "plain output."

    try:
        report = await loop.practice_local(
            experience,
            limit=2,
            max_new_tokens=128,
            source_origin="external_teacher",
            runner=runner,
        )
        assert report["attempted"] == 2
        assert report["completed"] == 2
        assert report["criteria_checked"] == 2
        assert report["criteria_passed"] == 1
        assert report["criteria_failed"] == 1
        by_objective = {item["objective_preview"]: item for item in report["practice"]}
        good = by_objective["Good task"]
        assert good["verification_status"] == "passed"
        assert good["verification_passed"] is True
        assert good["verification_checks"][0]["passed"] is True
        bad = by_objective["Bad task"]
        assert bad["exact_match"] is True
        assert bad["verification_status"] == "failed"
        assert bad["verification_passed"] is False
        assert bad["verification_checks"][0]["passed"] is False
        stored = loop.list_practice()
        assert {row["verification_status"] for row in stored} == {
            "passed",
            "failed",
        }
        assert any(row["verification_passed"] is False for row in stored)
        assert "acceptance criteria" in report["note"]
    finally:
        loop.close()
        experience.close()


async def test_local_practice_records_runner_errors_honestly(tmp_path):
    workspace = tmp_path / "workspace"
    experience = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    experience.append(_sample_records()[0])
    loop = LearningCycle(workspace)

    async def broken_runner(prompt: str, max_new_tokens: int) -> str:
        raise RuntimeError("local weights unavailable")

    try:
        report = await loop.practice_local(
            experience,
            limit=1,
            source_origin=EXTERNAL_TEACHER,
            runner=broken_runner,
        )
        assert report["status"] == "error"
        assert report["attempted"] == 1
        assert report["errors"] == 1
        row = report["practice"][0]
        assert row["status"] == "error"
        assert "local weights unavailable" in row["error"]
        assert loop.list_practice()[0]["status"] == "error"
    finally:
        loop.close()
        experience.close()


def test_practice_schema_migrates_existing_ledger_without_losing_rows(tmp_path):
    import sqlite3

    workspace = tmp_path / "workspace"
    db_path = workspace / ".synapse" / "learning_cycle.sqlite3"
    db_path.parent.mkdir(parents=True)
    db = sqlite3.connect(db_path)
    db.executescript("""
        CREATE TABLE learning_practice(
            practice_id TEXT PRIMARY KEY,
            example_key TEXT NOT NULL,
            source_experience_id TEXT NOT NULL,
            origin TEXT NOT NULL,
            objective_preview TEXT NOT NULL,
            local_provider TEXT NOT NULL,
            local_model TEXT NOT NULL,
            status TEXT NOT NULL,
            output_excerpt TEXT NOT NULL,
            output_hash TEXT,
            output_chars INTEGER NOT NULL,
            reference_hash TEXT,
            exact_match INTEGER,
            token_overlap REAL,
            error TEXT,
            created_at TEXT NOT NULL
        );
        INSERT INTO learning_practice VALUES(
            'prac_old', 'example-key', 'exp-1', 'external_teacher',
            'Old preview', 'local_transformers', 'local/old', 'completed',
            '', NULL, 0, NULL, NULL, NULL, NULL, '2026-12-25T00:00:00+00:00'
        );
        """)
    db.commit()
    db.close()
    loop = LearningCycle(workspace)
    try:
        rows = loop.list_practice()
        assert len(rows) == 1
        assert rows[0]["practice_id"] == "prac_old"
        assert rows[0]["verification_status"] == "not_evaluated"
        assert rows[0]["verification_passed"] is None
        assert rows[0]["verification_checks"] == []
    finally:
        loop.close()
    db = sqlite3.connect(db_path)
    columns = {row[1] for row in db.execute("PRAGMA table_info(learning_practice)").fetchall()}
    db.close()
    assert {
        "verification_status",
        "verification_passed",
        "verification_checks_json",
    } <= columns


def test_cycle_reflects_into_cognitive_memory_and_reports_readiness(tmp_path):
    workspace = tmp_path / "workspace"
    experience = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    for record in _sample_records():
        experience.append(record)
    loop = LearningCycle(workspace)
    memory = CognitiveMemoryStore(workspace / ".synapse" / "cognition.sqlite3")

    class FakeAutonomy:
        def training_readiness(self):
            return {
                "ready": False,
                "verified_records": 4,
                "required_records": 16,
                "blockers": ["auto_train_disabled", "not_enough_verified_experience"],
            }

    try:
        first = loop.run_cycle(
            experience,
            autonomy=FakeAutonomy(),
            memory_store=memory,
            max_items=10,
            tenant_id="tenant-a",
            actor_kind="principal",
            actor_id="operator-1",
        )
        assert first["cycle_id"].startswith("cyc_")
        assert first["trained"] is False
        assert first["changes_weights"] is False
        assert first["activated"] is False
        assert first["curriculum"]["item_count"] == 3
        assert first["readiness"]["blockers"] == [
            "auto_train_disabled",
            "not_enough_verified_experience",
        ]
        assert first["memory"]["created"] is True
        scope = CognitionScope(
            tenant_id="tenant-a",
            workspace_id=str(workspace.resolve()),
            user_id="operator-1",
        )
        record = memory.get(scope, first["memory"]["memory_id"])
        assert record is not None
        assert record.provenance == "growth:learning_cycle"
        assert record.source_kind == "system"
        assert set(record.tags) == {"learning_cycle", "growth", "curriculum"}
        assert "No weights were trained or activated" in record.content
        assert record.metadata["by_origin"][EXTERNAL_TEACHER] == 1

        second = loop.run_cycle(
            experience,
            autonomy=FakeAutonomy(),
            memory_store=memory,
            max_items=10,
            tenant_id="tenant-a",
            actor_kind="principal",
            actor_id="operator-1",
        )
        assert second["cycle_id"] != first["cycle_id"]
        assert second["curriculum"]["curriculum_id"] == first["curriculum"]["curriculum_id"]
        assert second["memory"]["created"] is False
        assert second["memory"]["memory_id"] == first["memory"]["memory_id"]
        assert len(loop.list_cycles()) == 2

        overview = loop.overview(experience, autonomy=FakeAutonomy())
        assert overview["learning"]["verified_examples"] == 3
        assert overview["learning"]["verified_by_origin"][EXTERNAL_TEACHER] == 1
        assert overview["learning"]["verified_by_origin"][LOCAL_MODEL] == 1
        assert overview["ledger"]["examples"] == 6
        assert overview["ledger"]["cycles"] == 2
        assert overview["readiness"]["blockers"] == [
            "auto_train_disabled",
            "not_enough_verified_experience",
        ]
        assert overview["trained_here"] is False
    finally:
        memory.close()
        loop.close()
        experience.close()
