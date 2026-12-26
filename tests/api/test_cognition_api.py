"""HTTP tests for the gated ACA cognitive shell."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.api.invocation_service import InvocationService
from synapse.api.platform_actions import register_platform_actions
from synapse.api.workspace_store import WorkspaceStore
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.capability_manager import CapabilityManager
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

pytestmark = pytest.mark.api


def _client(tmp_path, monkeypatch):
    app.state.rate_limiter.reset()
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    manager = CapabilityManager()
    for capability in DEFAULT_OPERATOR_CAPABILITIES:
        manager.grant(capability)
    service = InvocationService(
        capability_manager=manager,
        workspace_root=tmp_path,
        store=SqliteInvocationStore(tmp_path / "invocations.sqlite3"),
        approvals=ApprovalAuthority(WorkspaceStore(tmp_path / "workspace.sqlite3")),
    )
    register_platform_actions(service)
    monkeypatch.setattr("synapse.api.invocation_service.get_invocation_service", lambda: service)
    return TestClient(app), service, manager


def test_memory_api_retain_recall_consolidate_conflicts_and_forget(tmp_path, monkeypatch):
    client, _, _ = _client(tmp_path, monkeypatch)
    base = "/api/v1/cognition/memory"
    body = {
        "kind": "episodic",
        "content": "Release checklist: run pytest, black and flake8",
        "summary": "release verification steps",
        "provenance": "operator:test",
        "tags": ["release", "tests"],
        "confidence": 0.8,
        "dedupe_key": "release-checklist",
    }
    created = client.post(base, json=body, headers={"Idempotency-Key": "mem-retain-1"})
    assert created.status_code == 200, created.text
    payload = created.json()
    assert payload["created"] is True
    assert payload["memory"]["kind"] == "episodic"
    assert payload["memory"]["active"] is True
    assert payload["invocation_receipt"]["action_name"] == "memory_retain"
    memory_id = payload["memory"]["memory_id"]
    replay = client.post(base, json=body, headers={"Idempotency-Key": "mem-retain-1"})
    assert replay.status_code == 200
    assert replay.json()["memory"]["memory_id"] == memory_id
    assert replay.json()["invocation_receipt"]["duplicate"] is True

    duplicate = {
        "kind": "episodic",
        "content": "Duplicate observation about flaky suite",
        "provenance": "agent:one",
        "tags": ["flaky"],
    }
    first_dup = client.post(base, json=duplicate)
    second_dup = client.post(base, json=duplicate)
    assert first_dup.status_code == 200 and second_dup.status_code == 200
    assert first_dup.json()["memory"]["memory_id"] != second_dup.json()["memory"]["memory_id"]

    docker = client.post(
        base,
        json={
            "kind": "semantic",
            "content": "Deployment target uses docker",
            "provenance": "doc:deploy",
            "subject": "deploy target",
            "predicate": "uses",
            "object_value": "docker",
            "confidence": 0.7,
        },
    )
    metal = client.post(
        base,
        json={
            "kind": "semantic",
            "content": "Deployment target uses bare metal",
            "provenance": "operator:deploy",
            "subject": "deploy target",
            "predicate": "uses",
            "object_value": "bare metal",
            "confidence": 0.6,
        },
    )
    assert docker.status_code == 200 and metal.status_code == 200
    docker_id = docker.json()["memory"]["memory_id"]
    metal_id = metal.json()["memory"]["memory_id"]
    episode = client.post(
        base,
        json={
            "kind": "episodic",
            "content": "Verified procedure: run tests then tag",
            "provenance": "verified:release",
            "verification": "verified",
            "metadata": {"promote_to": "procedural"},
        },
    )
    assert episode.status_code == 200

    recall = client.get(base, params={"q": "release tests"})
    assert recall.status_code == 200, recall.text
    assert recall.json()["mode"] == "recall"
    assert memory_id in [item["memory_id"] for item in recall.json()["records"]]
    listing = client.get(base, params={"kind": "semantic"})
    assert listing.status_code == 200
    assert listing.json()["mode"] == "list"
    assert listing.json()["total"] == 2
    one = client.get(f"{base}/{memory_id}")
    assert one.status_code == 200
    assert one.json()["memory"]["memory_id"] == memory_id
    assert client.get(f"{base}/mem_missing").status_code == 404

    consolidated = client.post(f"{base}/consolidate", json={"promote": False})
    assert consolidated.status_code == 200, consolidated.text
    report = consolidated.json()["consolidation"]
    assert report["duplicates_merged"] == 1
    assert report["conflicts_new"] == 1
    assert report["promoted"] == 0
    assert len(report["promotion_candidates"]) == 1
    assert report["changes_weights"] is False
    assert report["promotion_granted"] is False
    assert consolidated.json()["invocation_receipt"]["action_name"] == "memory_consolidate"

    conflicts = client.get("/api/v1/cognition/conflicts", params={"status": "open"})
    assert conflicts.status_code == 200
    assert conflicts.json()["total"] == 1
    conflict = conflicts.json()["conflicts"][0]
    assert conflict["status"] == "open"
    resolved = client.post(
        f"/api/v1/cognition/conflicts/{conflict['conflict_id']}/resolve",
        json={
            "winner_memory_id": docker_id,
            "note": "operator confirmed docker",
            "verify_winner": True,
        },
        headers={"Idempotency-Key": "resolve-1"},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["resolution"]["status"] == "resolved"
    assert resolved.json()["resolution"]["superseded_memory_ids"] == [metal_id]
    assert resolved.json()["invocation_receipt"]["action_name"] == "conflict_resolve"
    assert client.get("/api/v1/cognition/conflicts").json()["total"] == 0
    assert (
        client.get("/api/v1/cognition/conflicts", params={"status": "resolved"}).json()["total"]
        == 1
    )

    promoted = client.post(f"{base}/consolidate", json={"promote": True})
    assert promoted.status_code == 200
    assert promoted.json()["consolidation"]["promoted"] == 1
    procedural = client.get(base, params={"kind": "procedural"})
    assert procedural.status_code == 200
    assert procedural.json()["total"] == 1
    assert procedural.json()["records"][0]["consolidated_from"]
    packed = client.get(
        "/api/v1/cognition/context",
        params={"q": "release tests", "max_chars": 120},
    )
    assert packed.status_code == 200, packed.text
    assert packed.json()["packed_chars"] <= 120
    assert packed.json()["citations"]
    assert packed.json()["compression_ratio"] >= 1.0

    forgotten = client.post(
        f"{base}/{memory_id}/forget",
        json={"reason": "cleanup"},
        headers={"Idempotency-Key": "forget-1"},
    )
    assert forgotten.status_code == 200, forgotten.text
    deletion = forgotten.json()["deletion"]
    assert deletion["forgotten"] is True
    assert deletion["removes_from_trained_weights"] is False
    assert forgotten.json()["invocation_receipt"]["action_name"] == "memory_forget"
    assert client.get(f"{base}/{memory_id}").status_code == 404
    deleted_view = client.get(f"{base}/{memory_id}", params={"include_deleted": True})
    assert deleted_view.status_code == 200
    assert deleted_view.json()["memory"]["deleted_at"] is not None
    assert client.post(f"{base}/mem_missing/forget").status_code == 404

    secret = client.post(
        base,
        json={
            "kind": "semantic",
            "content": "normal text",
            "provenance": "operator:test",
            "metadata": {"api_key": "do-not-store"},
        },
    )
    assert secret.status_code == 400
    assert "secret" in secret.json()["detail"]["error"].lower()
    bad_kind = client.post(
        base,
        json={
            "kind": "bogus",
            "content": "text",
            "provenance": "operator:test",
        },
    )
    assert bad_kind.status_code == 400
    assert bad_kind.json()["detail"]["status"] == "failed"


def test_project_api_lifecycle_checkpoints_task_link_and_resume(tmp_path, monkeypatch):
    client, _, _ = _client(tmp_path, monkeypatch)
    closed_task = client.post(
        "/api/v1/taskboard/tasks",
        json={"title": "Write spec", "description": "Write the engine spec"},
    )
    assert closed_task.status_code == 200
    closed_id = closed_task.json()["task"]["task_id"]
    claimed = client.post(
        f"/api/v1/taskboard/tasks/{closed_id}/claim",
        json={"agent_id": "agent-spec", "lease_seconds": 60},
    )
    lease = claimed.json()["lease_token"]
    submitted = client.post(
        f"/api/v1/taskboard/tasks/{closed_id}/submit",
        json={
            "agent_id": "agent-spec",
            "lease_token": lease,
            "result_summary": "spec written",
            "evidence": {"file": "SPEC.md"},
        },
    )
    assert submitted.status_code == 200
    accepted = client.post(f"/api/v1/taskboard/tasks/{closed_id}/accept", json={})
    assert accepted.status_code == 200
    open_task = client.post(
        "/api/v1/taskboard/tasks",
        json={"title": "Build renderer", "description": "Implement renderer"},
    )
    assert open_task.status_code == 200
    open_id = open_task.json()["task"]["task_id"]

    created = client.post(
        "/api/v1/cognition/projects",
        json={
            "title": "Game engine",
            "objective": "Build a modular game engine",
            "phases": [
                {
                    "phase_id": "research",
                    "name": "Research",
                    "status": "completed",
                    "progress": 1.0,
                },
                {"phase_id": "build", "name": "Build", "progress": 0.25},
            ],
            "external_ref": "engine-2026",
            "metadata": {"team": "core"},
        },
        headers={"Idempotency-Key": "project-create-1"},
    )
    assert created.status_code == 200, created.text
    created_payload = created.json()
    assert created_payload["created"] is True
    project_id = created_payload["project"]["project_id"]
    assert created_payload["project"]["version"] == 1
    assert created_payload["invocation_receipt"]["action_name"] == "project_create"
    replay = client.post(
        "/api/v1/cognition/projects",
        json={
            "title": "Game engine",
            "objective": "Build a modular game engine",
            "phases": [
                {
                    "phase_id": "research",
                    "name": "Research",
                    "status": "completed",
                    "progress": 1.0,
                },
                {"phase_id": "build", "name": "Build", "progress": 0.25},
            ],
            "external_ref": "engine-2026",
            "metadata": {"team": "core"},
        },
        headers={"Idempotency-Key": "project-create-1"},
    )
    assert replay.status_code == 200
    assert replay.json()["invocation_receipt"]["duplicate"] is True
    external_again = client.post(
        "/api/v1/cognition/projects",
        json={
            "title": "Other title",
            "objective": "ignored",
            "external_ref": "engine-2026",
        },
    )
    assert external_again.status_code == 200
    assert external_again.json()["created"] is False
    assert external_again.json()["project"]["project_id"] == project_id

    phase_update = client.post(
        f"/api/v1/cognition/projects/{project_id}/phase",
        json={
            "phase_id": "build",
            "status": "active",
            "progress": 0.4,
            "expected_version": 1,
        },
        headers={"Idempotency-Key": "phase-1"},
    )
    assert phase_update.status_code == 200, phase_update.text
    assert phase_update.json()["project"]["version"] == 2
    build_phase = next(
        item for item in phase_update.json()["project"]["phases"] if item["phase_id"] == "build"
    )
    assert build_phase["status"] == "active" and build_phase["progress"] == 0.4
    assert phase_update.json()["invocation_receipt"]["action_name"] == "project_phase"
    stale = client.post(
        f"/api/v1/cognition/projects/{project_id}/phase",
        json={"phase_id": "build", "progress": 0.5, "expected_version": 1},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["status"] == "conflict"

    linked = client.post(
        f"/api/v1/cognition/projects/{project_id}/link-task",
        json={
            "phase_id": "build",
            "task_id": closed_id,
            "expected_version": 2,
        },
        headers={"Idempotency-Key": "link-1"},
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["project"]["version"] == 3
    assert linked.json()["task_status"] == "completed"
    assert linked.json()["invocation_receipt"]["action_name"] == "link_task"
    linked_open = client.post(
        f"/api/v1/cognition/projects/{project_id}/link-task",
        json={"phase_id": "build", "task_id": open_id},
    )
    assert linked_open.status_code == 200
    assert linked_open.json()["project"]["version"] == 4
    missing_task = client.post(
        f"/api/v1/cognition/projects/{project_id}/link-task",
        json={"phase_id": "build", "task_id": "tb_missing"},
    )
    assert missing_task.status_code == 404

    checkpoint = client.post(
        f"/api/v1/cognition/projects/{project_id}/checkpoint",
        json={
            "note": "after research",
            "state": {
                "decisions": ["use SQLite WAL"],
                "changed_files": ["SPEC.md"],
                "tests_passed": ["test_spec"],
            },
            "expected_version": 4,
        },
        headers={"Idempotency-Key": "checkpoint-1"},
    )
    assert checkpoint.status_code == 200, checkpoint.text
    checkpoint_payload = checkpoint.json()["checkpoint"]
    checkpoint_id = checkpoint_payload["checkpoint_id"]
    assert len(checkpoint_payload["content_hash"]) == 64
    assert checkpoint_payload["project_version"] == 4
    assert checkpoint.json()["invocation_receipt"]["action_name"] == "project_checkpoint"

    listing = client.get("/api/v1/cognition/projects")
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json()["projects"][0]["project_id"] == project_id
    detail = client.get(f"/api/v1/cognition/projects/{project_id}")
    assert detail.status_code == 200
    assert detail.json()["progress"]["overall_progress"] == 0.7
    assert client.get("/api/v1/cognition/projects/proj_missing").status_code == 404
    checkpoints = client.get(f"/api/v1/cognition/projects/{project_id}/checkpoints")
    assert checkpoints.status_code == 200
    assert checkpoints.json()["count"] == 1
    assert checkpoints.json()["checkpoints"][0]["checkpoint_id"] == checkpoint_id
    events = client.get(f"/api/v1/cognition/projects/{project_id}/events").json()["events"]
    event_types = [event["event_type"] for event in events]
    assert event_types[0] == "project_created"
    assert "phase_updated" in event_types
    assert "task_linked" in event_types
    assert "checkpoint_recorded" in event_types

    resume = client.get(f"/api/v1/cognition/projects/{project_id}/resume")
    assert resume.status_code == 200, resume.text
    resumed = resume.json()
    assert resumed["resumed"] is True
    assert resumed["progress"]["overall_progress"] == 0.75
    assert resumed["progress"]["tasks_total"] == 2
    assert resumed["progress"]["tasks_done"] == 1
    assert [item["task_id"] for item in resumed["open_tasks"]] == [open_id]
    assert resumed["latest_checkpoint"]["checkpoint_id"] == checkpoint_id
    assert resumed["next_phase"]["phase_id"] == "build"
    assert "no work is executed" in resumed["note"]

    paused = client.post(
        f"/api/v1/cognition/projects/{project_id}/status",
        json={"status": "paused", "note": "waiting for review"},
    )
    assert paused.status_code == 200
    assert paused.json()["project"]["status"] == "paused"
    completed = client.post(
        f"/api/v1/cognition/projects/{project_id}/status",
        json={"status": "completed"},
    )
    assert completed.status_code == 200
    assert completed.json()["project"]["status"] == "completed"
    terminal_phase = client.post(
        f"/api/v1/cognition/projects/{project_id}/phase",
        json={"phase_id": "build", "progress": 0.9},
    )
    assert terminal_phase.status_code == 409
    terminal_status = client.post(
        f"/api/v1/cognition/projects/{project_id}/status",
        json={"status": "active"},
    )
    assert terminal_status.status_code == 409


def test_cognition_capabilities_team_and_evolution_preflight(tmp_path, monkeypatch):
    client, _, manager = _client(tmp_path, monkeypatch)
    manager.revoke("cognition:write")
    try:
        denied = client.post(
            "/api/v1/cognition/memory",
            json={
                "kind": "semantic",
                "content": "should not be stored",
                "provenance": "operator:test",
            },
        )
        assert denied.status_code == 403
        assert "cognition:write" in str(denied.json()["detail"]["error"])
    finally:
        manager.grant("cognition:write")

    manager.revoke("cognition:read")
    try:
        denied_read = client.post(
            "/api/v1/cognition/team/compose",
            json={"objective": "Разработать движок с тестами"},
        )
        assert denied_read.status_code == 403
        assert "cognition:read" in str(denied_read.json()["detail"]["error"])
    finally:
        manager.grant("cognition:read")

    composed = client.post(
        "/api/v1/cognition/team/compose",
        json={
            "objective": "Разработать движок с тестами",
            "max_agents": 5,
            "risk_level": 2,
        },
        headers={"Idempotency-Key": "team-1"},
    )
    assert composed.status_code == 200, composed.text
    team = composed.json()["team"]
    roles = [member["role"] for member in team["members"]]
    assert roles == ["supervisor", "planner", "architect", "developer", "reviewer"]
    assert team["grants_capabilities"] is False
    assert team["execution_authority"] is False
    assert all(member["can_execute_directly"] is False for member in team["members"])
    assert composed.json()["invocation_receipt"]["action_name"] == "team_compose"

    manager.revoke("fs:write")
    try:
        limited = client.post(
            "/api/v1/cognition/team/compose",
            json={"objective": "Implement and test code", "max_agents": 4},
        )
        assert limited.status_code == 200
        limited_team = limited.json()["team"]
        assert "developer" in limited_team["unavailable_roles"]
        assert "fs:write" in limited_team["missing_capabilities"]
        developer = next(
            member for member in limited_team["members"] if member["role"] == "developer"
        )
        assert "fs:write" not in developer["capability_scope"]
        assert developer["eligible"] is False
    finally:
        manager.grant("fs:write")

    levels = client.get("/api/v1/cognition/evolution/levels")
    assert levels.status_code == 200
    assert [item["level"] for item in levels.json()["levels"]] == [
        "L1",
        "L2",
        "L3",
        "L4",
        "L5",
    ]
    assert all(item["auto_apply"] is False for item in levels.json()["levels"])
    roles_response = client.get("/api/v1/cognition/roles")
    assert roles_response.status_code == 200
    assert len(roles_response.json()["roles"]) == 11

    l1 = client.post(
        "/api/v1/cognition/evolution/assess",
        json={
            "proposal": {
                "level": "L1",
                "title": "Consolidate memory",
                "description": "Deduplicate and flag contradictions.",
                "evidence_refs": ["memory:report"],
            }
        },
        headers={"Idempotency-Key": "assess-1"},
    )
    assert l1.status_code == 200, l1.text
    assert l1.json()["assessment"]["decision"] == "eligible"
    assert l1.json()["assessment"]["applied"] is False
    assert l1.json()["assessment"]["auto_apply"] is False
    assert l1.json()["invocation_receipt"]["action_name"] == "evolution_assess"

    l3 = client.post(
        "/api/v1/cognition/evolution/assess",
        json={
            "proposal": {
                "level": "L3",
                "title": "Adapter candidate",
                "description": "Train a LoRA candidate in isolation.",
                "evidence_refs": ["experiment:run-1"],
                "rollback_plan": "revert adapter pin",
            },
            "isolated_training": True,
            "evaluation_passed": True,
            "regression_passed": True,
            "holdout_passed": True,
            "rollback_ready": True,
        },
    )
    assert l3.status_code == 200
    assessment = l3.json()["assessment"]
    assert assessment["decision"] == "blocked"
    assert "owner_approval_required" in assessment["reasons"]
    assert assessment["approval_verified_by_server"] is False
    assert assessment["applied"] is False
    assert assessment["changes_promotion_gate"] is False

    l4 = client.post(
        "/api/v1/cognition/evolution/assess",
        json={
            "proposal": {
                "level": "L4",
                "title": "Add expert",
                "description": "Research expert routing.",
                "evidence_refs": ["experiment:plan"],
                "rollback_plan": "keep prior expert set",
            }
        },
    )
    assert l4.status_code == 200
    assert l4.json()["assessment"]["decision"] == "blocked"
    assert "research_only_runtime_not_implemented" in l4.json()["assessment"]["reasons"]
    invalid = client.post(
        "/api/v1/cognition/evolution/assess",
        json={"proposal": {"level": "L9", "title": "x", "description": "x"}},
    )
    assert invalid.status_code == 400
