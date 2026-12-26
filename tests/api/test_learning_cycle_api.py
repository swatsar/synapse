"""HTTP tests for the comprehensive learning cycle in the growth API."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from synapse.api.app import app
from synapse.experience import ExperienceRecord

pytestmark = pytest.mark.api


def _configure(monkeypatch, tmp_path):
    from synapse.growth import autonomy as autonomy_module
    from synapse.growth import network as growth_module

    workspace = str(tmp_path.resolve())
    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", workspace)
    monkeypatch.setenv("SYNAPSE_DB_PATH", str(tmp_path / "memory.sqlite3"))
    monkeypatch.setenv("SYNAPSE_VECTOR_DIR", str(tmp_path / "vectors"))
    growth_module._default_networks.pop(workspace, None)
    autonomy_module._loops.pop(workspace, None)
    return workspace


def _cleanup(tmp_path):
    from synapse.growth import autonomy as autonomy_module
    from synapse.growth import network as growth_module

    workspace = str(tmp_path.resolve())
    growth_module._default_networks.pop(workspace, None)
    autonomy_module._loops.pop(workspace, None)


def _seed_experiences(experience) -> None:
    experience.append(
        ExperienceRecord(
            task_id="task-ext",
            objective="Explain module boundaries",
            provider="opencode",
            model="opencode/teacher",
            execution_success=True,
            verifier_passed=True,
            verifier_status="passed",
            eligibility="eligible",
            inputs={"acceptance_criteria": ["output_contains:Teacher answer"]},
            acceptance_criteria=["output_contains:Teacher answer"],
            feedback={
                "training_text": (
                    "User: Explain module boundaries\n"
                    "Assistant: Teacher answer about boundaries."
                )
            },
            provenance={"source": "http_task"},
        )
    )
    experience.append(
        ExperienceRecord(
            task_id="task-local",
            objective="Write a small parser",
            provider="local_transformers",
            model="local/qwen",
            execution_success=True,
            verifier_passed=True,
            verifier_status="passed",
            eligibility="eligible",
            feedback={
                "training_text": ("User: Write a small parser\n" "Assistant: Local parser answer.")
            },
            provenance={"source": "http_task"},
        )
    )
    experience.append(
        ExperienceRecord(
            task_id="task-study",
            objective="What is the single execution gate?",
            provider="documentation",
            model=None,
            execution_success=True,
            verifier_passed=True,
            verifier_status="passed",
            eligibility="eligible",
            feedback={
                "training_text": (
                    "User: What is the single execution gate?\n"
                    "Assistant: InvocationService is the only gate."
                )
            },
            provenance={"source": "grounded_self_study"},
        )
    )
    experience.append(
        ExperienceRecord(
            task_id="task-candidate",
            objective="Draft release notes",
            provider="local_transformers",
            model="local/qwen",
            execution_success=True,
            verifier_passed=None,
            verifier_status="inconclusive",
            eligibility="ineligible",
            feedback={
                "candidate_training_text": (
                    "User: Draft release notes\n" "Assistant: Draft answer."
                )
            },
            provenance={"source": "http_task"},
        )
    )


def test_learning_cycle_api_actions_receipts_and_memory_reflection(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    try:
        with TestClient(app) as client:
            app.state.rate_limiter.reset()
            overview = client.get("/api/v1/growth/learning")
            assert overview.status_code == 200, overview.text
            initial = overview.json()
            assert initial["learning"]["records_total"] == 0
            assert "auto_train_disabled" in initial["readiness"]["blockers"]
            assert initial["ledger"]["curricula"] == 0
            assert initial["trained_here"] is False
            assert initial["self_development"]["protocol_version"] == "1.0"
            assert "growth_network" in initial
            # A read route must not create the ledger database.
            assert not (tmp_path / ".synapse" / "learning_cycle.sqlite3").exists()

            experience = client.app.state.container.experience_store
            _seed_experiences(experience)

            populated = client.get("/api/v1/growth/learning")
            assert populated.status_code == 200
            learning = populated.json()["learning"]
            assert learning["records_total"] == 4
            assert learning["verified_examples"] == 3
            assert learning["candidate_examples"] == 1
            assert learning["verified_by_origin"]["external_teacher"] == 1
            assert learning["verified_by_origin"]["local_model"] == 1
            assert learning["verified_by_origin"]["grounded_self_study"] == 1
            assert populated.json()["ledger"]["curricula"] == 0

            examples = client.get(
                "/api/v1/growth/learning/examples",
                params={"status": "verified"},
            )
            assert examples.status_code == 200
            examples_payload = examples.json()
            assert examples_payload["total"] == 3
            assert all(
                "sources" not in item and "training_text" not in item
                for item in examples_payload["examples"]
            )
            assert {item["origin"] for item in examples_payload["examples"]} == {
                "external_teacher",
                "local_model",
                "grounded_self_study",
            }
            assert (
                client.get(
                    "/api/v1/growth/learning/examples",
                    params={"status": "bogus"},
                ).status_code
                == 400
            )

            synced = client.post(
                "/api/v1/growth/learning/sync",
                headers={"Idempotency-Key": "learning-sync-1"},
            )
            assert synced.status_code == 200, synced.text
            assert synced.json()["sync"]["new_examples"] == 4
            assert synced.json()["invocation_receipt"]["action_name"] == "learning_sync"
            replay = client.post(
                "/api/v1/growth/learning/sync",
                headers={"Idempotency-Key": "learning-sync-1"},
            )
            assert replay.status_code == 200
            assert replay.json()["invocation_receipt"]["duplicate"] is True

            curriculum = client.post(
                "/api/v1/growth/learning/curriculum",
                params={"max_items": 10},
                headers={"Idempotency-Key": "curriculum-1"},
            )
            assert curriculum.status_code == 200, curriculum.text
            curriculum_payload = curriculum.json()["curriculum"]
            assert curriculum_payload["created"] is True
            assert curriculum_payload["item_count"] == 3
            assert curriculum_payload["by_origin"] == {
                "external_teacher": 1,
                "local_model": 1,
                "grounded_self_study": 1,
                "other": 0,
            }
            assert curriculum.json()["invocation_receipt"]["action_name"] == "learning_curriculum"
            repeat = client.post(
                "/api/v1/growth/learning/curriculum",
                params={"max_items": 10},
            )
            assert repeat.status_code == 200
            assert repeat.json()["curriculum"]["created"] is False
            assert (
                repeat.json()["curriculum"]["curriculum_id"] == curriculum_payload["curriculum_id"]
            )
            listed = client.get("/api/v1/growth/learning/curricula")
            assert listed.status_code == 200
            assert listed.json()["count"] == 1

            async def stub_local(prompt: str, max_new_tokens: int) -> str:
                assert max_new_tokens == 128
                return "Teacher answer about boundaries."

            monkeypatch.setattr(
                "synapse.growth.learning_cycle.resolve_local_model",
                lambda preferred_id=None: (
                    "local/stub",
                    stub_local,
                    None,
                ),
            )
            practice = client.post(
                "/api/v1/growth/learning/practice",
                params={
                    "limit": 1,
                    "max_new_tokens": 128,
                    "source_origin": "external_teacher",
                },
                headers={"Idempotency-Key": "practice-1"},
            )
            assert practice.status_code == 200, practice.text
            report = practice.json()["practice_report"]
            assert report["status"] == "completed"
            assert report["attempted"] == 1
            assert report["completed"] == 1
            assert report["practice"][0]["exact_match"] is True
            assert report["criteria_checked"] == 1
            assert report["criteria_passed"] == 1
            assert report["practice"][0]["verification_status"] == "passed"
            assert report["practice"][0]["local_model"] == "local/stub"
            assert report["changes_weights"] is False
            assert practice.json()["invocation_receipt"]["action_name"] == "learning_practice"
            history = client.get("/api/v1/growth/learning/practice")
            assert history.status_code == 200
            assert history.json()["count"] == 1

            cycle = client.post(
                "/api/v1/growth/learning/cycle",
                params={"max_items": 10},
                headers={"Idempotency-Key": "cycle-1"},
            )
            assert cycle.status_code == 200, cycle.text
            cycle_payload = cycle.json()["cycle"]
            assert cycle_payload["trained"] is False
            assert cycle_payload["changes_weights"] is False
            assert cycle_payload["activated"] is False
            assert cycle_payload["curriculum"]["item_count"] == 3
            assert "auto_train_disabled" in cycle_payload["readiness"]["blockers"]
            assert cycle_payload["memory"]["created"] is True
            assert cycle.json()["invocation_receipt"]["action_name"] == "learning_cycle"
            memory = client.get(
                "/api/v1/cognition/memory",
                params={"q": "learning cycle verified examples"},
            )
            assert memory.status_code == 200, memory.text
            records = memory.json()["records"]
            assert records
            assert any(
                item["provenance"] == "growth:learning_cycle"
                and "No weights were trained or activated" in item["content"]
                for item in records
            )

            service = client.app.state.container.invocation_service
            manager = service.capability_manager
            manager.revoke("cognition:write")
            try:
                denied = client.post("/api/v1/growth/learning/cycle")
                assert denied.status_code == 403
                assert "cognition:write" in str(denied.json()["detail"]["error"])
            finally:
                manager.grant("cognition:write")
            manager.revoke("llm:route")
            try:
                denied_practice = client.post("/api/v1/growth/learning/practice")
                assert denied_practice.status_code == 403
                assert "llm:route" in str(denied_practice.json()["detail"]["error"])
            finally:
                manager.grant("llm:route")
    finally:
        _cleanup(tmp_path)


def test_learning_cycle_practice_reports_blocked_without_local_model(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    try:
        monkeypatch.setattr(
            "synapse.growth.learning_cycle.resolve_local_model",
            lambda preferred_id=None: (
                None,
                None,
                "no_downloaded_local_model",
            ),
        )
        with TestClient(app) as client:
            app.state.rate_limiter.reset()
            experience = client.app.state.container.experience_store
            _seed_experiences(experience)
            response = client.post(
                "/api/v1/growth/learning/practice",
                params={"limit": 1, "source_origin": "external_teacher"},
            )
            assert response.status_code == 200, response.text
            report = response.json()["practice_report"]
            assert report["status"] == "blocked"
            assert report["reason"] == "no_downloaded_local_model"
            assert report["attempted"] == 0
            assert report["changes_weights"] is False
            history = client.get("/api/v1/growth/learning/practice")
            assert history.json()["count"] == 0
    finally:
        _cleanup(tmp_path)
