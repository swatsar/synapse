"""Unit tests for the ACA stage-0 cognitive shell."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from synapse.cognition import (
    AGENT_ROLE_CATALOG,
    CognitionConflict,
    CognitionNotFound,
    CognitionScope,
    CognitionValidationError,
    CognitiveMemoryStore,
    EvolutionLevel,
    EvolutionProposal,
    MemoryKind,
    ProjectStateStore,
    ProjectStatus,
    assess_evolution,
    compose_team,
    evolution_policy,
    project_progress,
    role_catalog,
)

pytestmark = pytest.mark.unit


def _scope(
    tmp_path: Path,
    *,
    tenant: str = "tenant-a",
    user: str = "user-1",
) -> CognitionScope:
    return CognitionScope(
        tenant_id=tenant,
        workspace_id=str((tmp_path / "workspace").resolve()),
        user_id=user,
    )


def test_memory_six_kinds_recall_and_scope_isolation(tmp_path):
    scope = _scope(tmp_path)
    store = CognitiveMemoryStore(tmp_path / "cognition.sqlite3")
    entries = [
        ("working", "current task context for editor", ["context"]),
        ("episodic", "ran pytest suite for release", ["tests"]),
        ("semantic", "project architecture uses one invocation gate", ["architecture"]),
        ("procedural", "release checklist: run pytest then black", ["tests", "release"]),
        ("prospective", "next: verify docs before release", ["release"]),
        ("project", "engine phase progress is 58 percent", ["project"]),
    ]
    ids = {}
    for index, (kind, content, tags) in enumerate(entries):
        record, created = store.remember(
            scope,
            kind,
            content,
            provenance="operator:test",
            source_kind="operator",
            source_id="operator-1",
            tags=tags,
            confidence=0.8,
            dedupe_key=f"seed-{index}",
            actor_kind="operator",
            actor_id="operator-1",
        )
        assert created is True
        assert record.kind is MemoryKind(kind)
        ids[kind] = record.memory_id
    assert len(ids) == 6

    records, total = store.list_records(scope)
    assert total == 6 and len(records) == 6
    filtered, total = store.list_records(scope, kind="procedural")
    assert total == 1 and filtered[0].memory_id == ids["procedural"]
    tag_records, _ = store.list_records(scope, tag="release")
    assert {item.kind.value for item in tag_records} == {"procedural", "prospective"}

    recalled = store.recall(scope, "release pytest")
    recalled_ids = [item.memory_id for item in recalled]
    assert ids["episodic"] in recalled_ids
    assert ids["procedural"] in recalled_ids
    tuned = store.recall(scope, "invocation", kinds=[MemoryKind.SEMANTIC])
    assert [item.memory_id for item in tuned] == [ids["semantic"]]
    tagged = store.recall(scope, "release", tags=["tests"])
    assert all("tests" in item.tags for item in tagged)
    assert store.recall(scope, "completely-unrelated-term") == []

    other_tenant = _scope(tmp_path, tenant="tenant-b")
    other_user = _scope(tmp_path, user="user-2")
    assert store.recall(other_tenant, "release") == []
    assert store.recall(other_user, "release") == []
    assert store.list_records(other_tenant)[0] == []
    assert store.get(other_tenant, ids["episodic"]) is None

    events = store.list_events(scope)
    assert [event["event_type"] for event in events] == ["memory_retained"] * 6
    one_events = store.list_events(scope, memory_id=ids["semantic"])
    assert len(one_events) == 1 and one_events[0]["memory_id"] == ids["semantic"]
    store.close()


def test_memory_dedupe_supersede_validation_and_secrets(tmp_path):
    scope = _scope(tmp_path)
    store = CognitiveMemoryStore(tmp_path / "cognition.sqlite3")
    first, created = store.remember(
        scope,
        "semantic",
        "The gate is single.",
        provenance="operator:test",
        dedupe_key="fact-1",
        tags=["gate"],
        confidence=0.6,
    )
    assert created is True
    duplicate, created = store.remember(
        scope,
        "semantic",
        "The gate is single.",
        provenance="operator:test",
        dedupe_key="fact-1",
    )
    assert created is False
    assert duplicate.memory_id == first.memory_id
    assert duplicate.revision == 1

    upgraded, created = store.remember(
        scope,
        "semantic",
        "The gate is single.",
        provenance="verifier:test",
        verification="verified",
        dedupe_key="fact-1",
        tags=["reviewed"],
    )
    assert created is False
    assert upgraded.memory_id == first.memory_id
    assert upgraded.verification == "verified"
    assert upgraded.revision == 2
    assert set(upgraded.tags) == {"gate", "reviewed"}

    replacement, created = store.remember(
        scope,
        "semantic",
        "The gate is single and durable.",
        provenance="operator:test",
        dedupe_key="fact-1",
    )
    assert created is True
    assert replacement.supersedes == first.memory_id
    old = store.get(scope, first.memory_id)
    assert old is not None and old.superseded_by == replacement.memory_id
    hits = store.recall(scope, "gate durable")
    assert [item.memory_id for item in hits] == [replacement.memory_id]
    active, total = store.list_records(scope)
    assert total == 1 and active[0].memory_id == replacement.memory_id
    everything, _ = store.list_records(scope, include_superseded=True)
    assert len(everything) == 2

    with pytest.raises(CognitionValidationError, match="secret"):
        store.remember(
            scope,
            "semantic",
            "api_key=abcdef123456",
            provenance="operator:test",
        )
    with pytest.raises(CognitionValidationError, match="secret"):
        store.remember(
            scope,
            "semantic",
            "normal content",
            provenance="operator:test",
            metadata={"api_key": "do-not-store"},
        )
    with pytest.raises(CognitionValidationError, match="secret"):
        store.remember(
            scope,
            "semantic",
            "normal content",
            provenance="operator:test",
            metadata={"auth": {"password": "hidden"}},
        )
    with pytest.raises(CognitionValidationError, match="confidence"):
        store.remember(scope, "semantic", "x", provenance="test", confidence=2.0)
    with pytest.raises(CognitionValidationError, match="kind"):
        store.remember(scope, "bogus", "x", provenance="test")
    with pytest.raises(CognitionValidationError, match="verification"):
        store.remember(scope, "semantic", "x", provenance="test", verification="maybe")
    with pytest.raises(CognitionValidationError, match="provenance"):
        store.remember(scope, "semantic", "x", provenance="")
    with pytest.raises(CognitionValidationError, match="secret"):
        store.remember(
            scope,
            "semantic",
            "x",
            provenance="operator:api_key=abcdef123456",
        )
    structured_a, created = store.remember(
        scope,
        "semantic",
        "Deployment target uses container runtime",
        provenance="doc:deploy",
        subject="deploy target",
        predicate="uses",
        object_value="docker",
        dedupe_key="structured-fact",
    )
    assert created is True
    structured_b, created = store.remember(
        scope,
        "semantic",
        "Deployment target uses container runtime",
        provenance="doc:deploy",
        subject="deploy target",
        predicate="uses",
        object_value="podman",
        dedupe_key="structured-fact",
    )
    assert created is True
    assert structured_b.supersedes == structured_a.memory_id
    with pytest.raises(CognitionValidationError, match="ttl_seconds"):
        store.remember(
            scope,
            "working",
            "x",
            provenance="test",
            ttl_seconds=10,
            expires_at="2099-01-01T00:00:00+00:00",
        )
    with pytest.raises(CognitionValidationError, match="future"):
        store.remember(
            scope,
            "working",
            "x",
            provenance="test",
            expires_at="2000-01-01T00:00:00+00:00",
        )
    store.close()


def test_memory_ttl_expiry_and_forget_are_tombstones(tmp_path):
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    scope = _scope(tmp_path)
    store = CognitiveMemoryStore(tmp_path / "cognition.sqlite3", clock=lambda: now[0])
    working, _ = store.remember(
        scope,
        "working",
        "scratch context for current run",
        provenance="system:test",
        ttl_seconds=10,
    )
    prospective, _ = store.remember(
        scope,
        "prospective",
        "follow up with operator next week",
        provenance="system:test",
        ttl_seconds=100,
    )
    now[0] = now[0] + timedelta(seconds=11)
    assert store.recall(scope, "scratch") == []
    active, total = store.list_records(scope)
    assert total == 1 and active[0].memory_id == prospective.memory_id
    report = store.consolidate(scope)
    assert report["expired"] == 1
    assert report["expired_memory_ids"] == [working.memory_id]
    assert report["changes_weights"] is False
    assert report["promotion_granted"] is False
    expired = store.get(scope, working.memory_id)
    assert expired is not None and expired.expired_at is not None
    with_expired, _ = store.list_records(scope, include_expired=True)
    assert len(with_expired) == 2

    forgotten = store.forget(scope, prospective.memory_id, actor_id="operator-1", reason="obsolete")
    assert forgotten["forgotten"] is True
    assert forgotten["removes_from_trained_weights"] is False
    assert "neural unlearning" in forgotten["note"]
    again = store.forget(scope, prospective.memory_id)
    assert again["already_deleted"] is True
    assert store.recall(scope, "operator") == []
    with pytest.raises(CognitionNotFound):
        store.forget(scope, "mem_missing")
    events = store.list_events(scope)
    assert any(event["event_type"] == "memory_forgotten" for event in events)
    store.close()


def test_memory_consolidation_dedup_conflicts_and_promotion(tmp_path):
    scope = _scope(tmp_path)
    store = CognitiveMemoryStore(tmp_path / "cognition.sqlite3")
    first, _ = store.remember(
        scope,
        "episodic",
        "Observed flaky test in suite",
        provenance="run:1",
        confidence=0.5,
        tags=["flaky"],
    )
    second, _ = store.remember(
        scope,
        "episodic",
        "Observed   flaky test in suite",
        provenance="run:2",
        verification="verified",
        confidence=0.7,
        tags=["flaky"],
    )
    docker, _ = store.remember(
        scope,
        "semantic",
        "Deployment target uses docker.",
        provenance="doc:deploy",
        subject="deploy target",
        predicate="uses",
        object_value="docker",
        confidence=0.7,
    )
    metal, _ = store.remember(
        scope,
        "semantic",
        "Deployment target uses bare metal.",
        provenance="operator:deploy",
        subject="Deploy Target",
        predicate="uses",
        object_value="bare metal",
        confidence=0.6,
    )
    procedure, _ = store.remember(
        scope,
        "episodic",
        "Procedure for release: run tests then tag",
        provenance="verified:release",
        verification="verified",
        metadata={"promote_to": "procedural"},
    )
    note_only, _ = store.remember(
        scope,
        "episodic",
        "Verified note without a promotion target",
        provenance="verified:note",
        verification="verified",
    )

    dry = store.consolidate(scope)
    assert dry["duplicates_merged"] == 1
    assert dry["superseded_memory_ids"] == [first.memory_id]
    assert dry["conflicts_detected"] == 1
    assert dry["conflicts_new"] == 1
    assert dry["open_conflicts"] == 1
    assert dry["promoted"] == 0
    assert [item["memory_id"] for item in dry["promotion_candidates"]] == [procedure.memory_id]
    keeper = store.get(scope, second.memory_id)
    assert keeper is not None
    assert keeper.superseded_by is None
    assert first.memory_id in keeper.consolidated_from
    loser = store.get(scope, first.memory_id)
    assert loser is not None and loser.superseded_by == second.memory_id
    hits = store.recall(scope, "flaky")
    assert [item.memory_id for item in hits] == [second.memory_id]

    conflicts, total = store.list_conflicts(scope)
    assert total == 1 and len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict["status"] == "open"
    assert {item["memory_id"] for item in conflict["candidates"]} == {
        docker.memory_id,
        metal.memory_id,
    }

    repeat = store.consolidate(scope)
    assert repeat["duplicates_merged"] == 0
    assert repeat["conflicts_detected"] == 1
    assert repeat["conflicts_new"] == 0
    assert repeat["conflicts_updated"] == 0
    assert repeat["open_conflicts"] == 1

    resolved = store.resolve_conflict(
        scope,
        conflict["conflict_id"],
        winner_memory_id=docker.memory_id,
        verify_winner=True,
        note="confirmed by operator",
        actor_id="operator-1",
    )
    assert resolved["status"] == "resolved"
    assert resolved["superseded_memory_ids"] == [metal.memory_id]
    winner = store.get(scope, docker.memory_id)
    assert winner is not None and winner.verification == "verified"
    assert store.list_conflicts(scope, status="open")[1] == 0
    assert store.list_conflicts(scope, status="resolved")[1] == 1
    with pytest.raises(CognitionConflict):
        store.resolve_conflict(scope, conflict["conflict_id"], winner_memory_id=docker.memory_id)
    with pytest.raises(CognitionNotFound):
        store.resolve_conflict(scope, "cf_missing")

    promoted = store.consolidate(scope, promote=True)
    assert promoted["promoted"] == 1
    assert promoted["changes_weights"] is False
    assert promoted["promotion_granted"] is False
    promoted_records, total = store.list_records(scope, kind="procedural")
    assert total == 1
    promoted_record = promoted_records[0]
    assert promoted_record.consolidated_from == (procedure.memory_id,)
    assert promoted_record.verification == "verified"
    assert promoted_record.dedupe_key == f"consolidated:{procedure.memory_id}"
    assert note_only.memory_id not in promoted_record.consolidated_from
    again = store.consolidate(scope, promote=True)
    assert again["promoted"] == 0
    assert store.list_records(scope, kind="procedural")[1] == 1
    event_types = [event["event_type"] for event in store.list_events(scope)]
    assert "memory_promoted" in event_types
    assert "conflict_detected" in event_types
    assert "conflict_resolved" in event_types
    assert "memory_consolidated" in event_types
    store.close()


def test_memory_context_pack_is_bounded_compressed_and_read_only(tmp_path):
    scope = _scope(tmp_path)
    store = CognitiveMemoryStore(tmp_path / "cognition.sqlite3")
    long_content = " ".join(
        ["Release checklist requires running pytest, black, flake8 and archiving logs."] * 12
    )
    first, _ = store.remember(
        scope,
        "procedural",
        long_content,
        provenance="operator:test",
        tags=["release", "tests"],
        confidence=0.9,
    )
    second, _ = store.remember(
        scope,
        "semantic",
        "The release gate runs pytest before publishing artifacts.",
        provenance="operator:test",
        tags=["release"],
        confidence=0.8,
    )
    event_count_before = len(store.list_events(scope))
    revision_before = store.get(scope, first.memory_id).revision
    packed = store.context_pack(scope, "release pytest", max_chars=160, limit=5)
    assert packed["included"] >= 1
    assert packed["packed_chars"] <= 160
    assert len(packed["packed"]) <= 160
    assert packed["citations"]
    assert set(packed["citations"]) <= {first.memory_id, second.memory_id}
    assert packed["original_chars"] >= packed["packed_chars"]
    assert packed["compression_ratio"] >= 1.0
    assert "originals remain" in packed["note"]
    assert len(store.list_events(scope)) == event_count_before
    assert store.get(scope, first.memory_id).revision == revision_before
    assert store.context_pack(scope, "unmatched-token-xyz")["packed"] == ""
    with pytest.raises(CognitionValidationError, match="max_chars"):
        store.context_pack(scope, "release", max_chars=10)
    store.close()


def test_project_store_lifecycle_phases_checkpoints_resume_and_isolation(tmp_path):
    scope = _scope(tmp_path)
    db_path = tmp_path / "cognition.sqlite3"
    store = ProjectStateStore(db_path)
    project, created = store.create_project(
        scope,
        title="Game engine",
        objective="Build a small modular game engine",
        phases=[
            {
                "phase_id": "research",
                "name": "Research",
                "acceptance": ["read repository"],
            },
            {
                "phase_id": "build",
                "name": "Build",
                "progress": 0.25,
                "weight": 2.0,
            },
        ],
        board_id="dev",
        external_ref="project-ext-1",
        metadata={"team": "core"},
        created_by_kind="operator",
        created_by_id="operator-1",
    )
    assert created is True
    assert project.status is ProjectStatus.ACTIVE
    assert [phase.phase_id for phase in project.phases] == ["research", "build"]
    assert project.version == 1
    duplicate, created = store.create_project(
        scope,
        title="Different title ignored",
        objective="ignored",
        external_ref="project-ext-1",
    )
    assert created is False and duplicate.project_id == project.project_id

    second, created = store.create_project(scope, title="Smaller task", objective="Summarize notes")
    assert created is True
    listed, total = store.list_projects(scope, status="active")
    assert total == 2 and len(listed) == 2
    with pytest.raises(CognitionValidationError, match="status"):
        store.list_projects(scope, status="bogus")
    other_user = _scope(tmp_path, user="user-2")
    assert store.get_project(other_user, project.project_id) is None
    assert store.list_projects(other_user)[0] == []

    updated = store.update_phase(
        scope,
        project.project_id,
        "research",
        status="completed",
        progress=1.0,
        note="requirements collected",
        expected_version=1,
        actor_id="operator-1",
    )
    assert updated.version == 2
    research = next(p for p in updated.phases if p.phase_id == "research")
    assert research.status.value == "completed"
    assert research.progress == 1.0
    with pytest.raises(CognitionConflict, match="version"):
        store.update_phase(scope, project.project_id, "build", progress=0.5, expected_version=1)
    with pytest.raises(CognitionNotFound, match="phase"):
        store.update_phase(scope, project.project_id, "missing", progress=0.5)
    with pytest.raises(CognitionValidationError, match="no phase fields"):
        store.update_phase(scope, project.project_id, "build")

    linked = store.link_task(scope, project.project_id, "build", "tb_task1", expected_version=2)
    assert linked.version == 3
    idempotent = store.link_task(scope, project.project_id, "build", "tb_task1")
    assert idempotent.version == 3
    linked = store.link_task(scope, project.project_id, "build", "tb_task2")
    assert linked.version == 4
    with pytest.raises(CognitionConflict, match="another phase"):
        store.link_task(scope, project.project_id, "research", "tb_task2")
    with pytest.raises(CognitionValidationError, match="task_id"):
        store.link_task(scope, project.project_id, "build", "bad task id")

    without_tasks = project_progress(linked)
    assert without_tasks["overall_progress"] == 0.5
    assert without_tasks["tasks_total"] == 2
    with_tasks = project_progress(linked, {"tb_task1": "completed", "tb_task2": "claimed"})
    assert with_tasks["overall_progress"] == 0.8333
    assert with_tasks["tasks_done"] == 1
    assert with_tasks["tasks_in_progress"] == 1
    build = next(item for item in with_tasks["phases"] if item["phase_id"] == "build")
    assert build["progress_source"] == "tasks"
    assert build["computed_progress"] == 0.75

    checkpoint = store.record_checkpoint(
        scope,
        project.project_id,
        note="after research",
        state={
            "decisions": ["use sqlite WAL"],
            "changed_files": ["synapse/cognition/projects.py"],
            "tests_passed": ["test_project_store"],
            "open_questions": ["which renderer?"],
        },
        expected_version=4,
        actor_id="operator-1",
    )
    assert checkpoint["checkpoint_id"].startswith("cp_")
    assert len(checkpoint["content_hash"]) == 64
    assert checkpoint["project_version"] == 4
    assert checkpoint["project_snapshot"]["project_id"] == project.project_id
    assert checkpoint["state"]["decisions"] == ["use sqlite WAL"]
    checkpoints = store.list_checkpoints(scope, project.project_id)
    assert len(checkpoints) == 1
    assert checkpoints[0]["checkpoint_id"] == checkpoint["checkpoint_id"]
    fetched = store.get_checkpoint(scope, project.project_id, checkpoint["checkpoint_id"])
    assert fetched is not None and "project_snapshot" in fetched
    with pytest.raises(CognitionValidationError, match="secret"):
        store.record_checkpoint(
            scope,
            project.project_id,
            note="bad",
            state={"api_key": "hidden"},
        )
    with pytest.raises(CognitionValidationError, match="note"):
        store.record_checkpoint(scope, project.project_id, note="")

    resumed = store.resume(
        scope,
        project.project_id,
        task_statuses={"tb_task1": "completed", "tb_task2": "claimed"},
        open_tasks=[{"task_id": "tb_task2", "status": "claimed"}],
    )
    assert resumed["resumed"] is True
    assert resumed["progress"]["tasks_total"] == 2
    assert resumed["latest_checkpoint"]["checkpoint_id"] == checkpoint["checkpoint_id"]
    assert resumed["checkpoints_count"] == 1
    assert resumed["next_phase"]["phase_id"] == "build"
    assert resumed["open_tasks"][0]["task_id"] == "tb_task2"
    assert "no work is executed" in resumed["note"]
    events = store.list_events(scope, project.project_id)
    event_types = [event["event_type"] for event in events]
    assert event_types[0] == "project_created"
    assert "phase_updated" in event_types
    assert "task_linked" in event_types
    assert "checkpoint_recorded" in event_types

    paused = store.update_status(scope, project.project_id, "paused", note="waiting")
    assert paused.status is ProjectStatus.PAUSED
    completed = store.update_status(scope, project.project_id, "completed")
    assert completed.status is ProjectStatus.COMPLETED
    with pytest.raises(CognitionConflict, match="terminal"):
        store.update_phase(scope, project.project_id, "build", progress=0.9)
    with pytest.raises(CognitionConflict, match="illegal"):
        store.update_status(scope, project.project_id, "active")
    store.close()

    reopened = ProjectStateStore(db_path)
    restored = reopened.get_project(scope, project.project_id)
    assert restored is not None and restored.status is ProjectStatus.COMPLETED
    assert restored.phases[1].task_ids == ("tb_task1", "tb_task2")
    reopened.close()


def test_team_compose_capability_intersection_and_determinism():
    objective = "Разработать движок с тестами и обучить модель на данных"
    available = {
        "goal:read",
        "taskboard:read",
        "taskboard:manage",
        "memory:read",
        "llm:route",
        "fs:read",
        "code:analyze",
    }
    plan = compose_team(objective, available_capabilities=available, max_agents=6, risk_level=2)
    roles = [member.role for member in plan.members]
    assert roles == [
        "supervisor",
        "planner",
        "architect",
        "developer",
        "reviewer",
        "tester",
    ]
    assert plan.deterministic is True
    assert plan.grants_capabilities is False
    assert plan.execution_authority is False
    assert (
        plan.to_dict()
        == compose_team(
            objective, available_capabilities=available, max_agents=6, risk_level=2
        ).to_dict()
    )
    for member in plan.members:
        assert member.grants_capabilities is False
        assert member.can_execute_directly is False
        assert set(member.capability_scope) <= available
        assert set(member.capability_scope) <= set(member.required_capabilities)
    assert "fs:write" in plan.missing_capabilities
    assert "developer" in plan.unavailable_roles

    limited = compose_team(
        "Summarize meeting notes",
        available_capabilities=["goal:read"],
        max_agents=1,
        risk_level=1,
    )
    assert [member.role for member in limited.members] == ["supervisor"]
    assert limited.members[0].eligible is False

    risky = compose_team(
        "Summarize meeting notes",
        available_capabilities=available,
        max_agents=6,
        risk_level=3,
    )
    risky_roles = [member.role for member in risky.members]
    assert risky_roles == ["supervisor", "planner", "reviewer"]

    with pytest.raises(CognitionValidationError, match="objective"):
        compose_team("   ")
    with pytest.raises(CognitionValidationError, match="max_agents"):
        compose_team("x", max_agents=0)
    with pytest.raises(CognitionValidationError, match="risk_level"):
        compose_team("x", risk_level=6)
    with pytest.raises(CognitionValidationError, match="available_capabilities"):
        compose_team("x", available_capabilities="fs:read")
    catalog = role_catalog()
    assert len(catalog) == len(AGENT_ROLE_CATALOG) == 11
    assert len({item["role"] for item in catalog}) == 11
    all_required = {capability for item in catalog for capability in item["required_capabilities"]}
    assert "model:train" not in all_required
    assert "model:activate" not in all_required
    assert all(item["adapter_hint"] == "shared_core" for item in catalog)


def test_evolution_assessment_gates_and_honesty():
    l1 = assess_evolution(
        {
            "level": "L1",
            "title": "Consolidate project memory",
            "description": "Merge duplicates and flag contradictions.",
            "evidence_refs": ["memory:consolidation-report"],
        }
    )
    assert l1["decision"] == "eligible"
    assert l1["changes_weights"] is False
    assert l1["auto_apply"] is False and l1["applied"] is False
    assert l1["changes_promotion_gate"] is False
    blocked_l1 = assess_evolution(
        {
            "level": EvolutionLevel.L1_MEMORY,
            "title": "No evidence",
            "description": "Missing evidence.",
        }
    )
    assert blocked_l1["decision"] == "blocked"
    assert "evidence_required" in blocked_l1["reasons"]

    l2_base = {
        "level": "skills",
        "title": "Add verified skill note",
        "description": "Procedural memory from verified episodes.",
        "evidence_refs": ["verified:episode"],
    }
    denied_l2 = assess_evolution(l2_base)
    assert denied_l2["decision"] == "blocked"
    assert "evaluation_verified_required" in denied_l2["reasons"]
    ready_l2 = assess_evolution(l2_base, evaluation_passed=True)
    assert ready_l2["decision"] == "eligible_for_review"
    assert ready_l2["implementation"] == "policy_only"
    assert ready_l2["applied"] is False

    l3 = EvolutionProposal(
        level=EvolutionLevel.L3_ADAPTERS,
        title="Train adapter candidate",
        description="Controlled LoRA candidate for a verified skill.",
        evidence_refs=["experiment:run-1"],
        rollback_plan="revert adapter pin to previous active id",
    )
    base_l3 = assess_evolution(l3)
    assert base_l3["decision"] == "blocked"
    assert {
        "owner_approval_required",
        "isolated_training_required",
        "evaluation_required",
        "regression_check_required",
        "holdout_check_required",
        "rollback_artifact_required",
    } <= set(base_l3["reasons"])
    full_l3 = assess_evolution(
        l3,
        owner_approved=True,
        isolated_training=True,
        evaluation_passed=True,
        regression_passed=True,
        holdout_passed=True,
        rollback_ready=True,
    )
    assert full_l3["decision"] == "eligible_for_promotion_review"
    assert full_l3["applied"] is False and full_l3["auto_apply"] is False
    assert full_l3["changes_weights"] is True
    assert full_l3["requires_existing_promotion_gate"] is True
    assert full_l3["changes_promotion_gate"] is False
    gate_changed = assess_evolution(
        l3,
        owner_approved=True,
        isolated_training=True,
        evaluation_passed=True,
        regression_passed=True,
        holdout_passed=True,
        rollback_ready=True,
        promotion_gate_unchanged=False,
    )
    assert gate_changed["decision"] == "blocked"
    assert "promotion_gate_must_remain_unchanged" in gate_changed["reasons"]

    for level in (EvolutionLevel.L4_EXPERTS, EvolutionLevel.L5_ARCHITECTURE):
        proposal = EvolutionProposal(
            level=level,
            title="Research change",
            description="Experimental structural work.",
            evidence_refs=["experiment:plan"],
            rollback_plan="keep previous architecture",
        )
        assessed = assess_evolution(
            proposal,
            owner_approved=True,
            isolated_training=True,
            evaluation_passed=True,
            regression_passed=True,
            holdout_passed=True,
            rollback_ready=True,
        )
        assert assessed["decision"] == "blocked"
        assert assessed["supported"] is False
        assert assessed["implementation"] == "research_only"
        assert "research_only_runtime_not_implemented" in assessed["reasons"]
        assert assessed["applied"] is False

    with pytest.raises(CognitionValidationError, match="evolution level"):
        assess_evolution({"level": "L9", "title": "x", "description": "x"})
    with pytest.raises(CognitionValidationError, match="title"):
        assess_evolution({"level": "L1", "title": "", "description": "x"})
    with pytest.raises(CognitionValidationError, match="risk_level"):
        assess_evolution(
            {
                "level": "L1",
                "title": "x",
                "description": "x",
                "risk_level": 9,
            }
        )
    with pytest.raises(CognitionValidationError, match="evidence_refs"):
        assess_evolution(
            {
                "level": "L1",
                "title": "x",
                "description": "x",
                "evidence_refs": "not-a-list",
            }
        )
    policy = evolution_policy()
    assert [item["level"] for item in policy] == ["L1", "L2", "L3", "L4", "L5"]
    assert all(item["auto_apply"] is False for item in policy)
    policy[0]["name"] = "mutated"
    assert evolution_policy()[0]["name"] == "memory"
