"""HTTP tests for own neural-core status and owner-approved candidate training."""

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


def _cleanup(tmp_path):
    from synapse.growth import autonomy as autonomy_module
    from synapse.growth import network as growth_module

    workspace = str(tmp_path.resolve())
    growth_module._default_networks.pop(workspace, None)
    autonomy_module._loops.pop(workspace, None)


def _seed_experiences(experience) -> None:
    for index in range(8):
        experience.append(
            ExperienceRecord(
                task_id=f"core-seed-{index}",
                objective=f"Explain feature {index}",
                provider="opencode" if index % 2 == 0 else "local_transformers",
                model="opencode/teacher" if index % 2 == 0 else "local/qwen",
                execution_success=True,
                verifier_passed=True,
                verifier_status="passed",
                eligibility="eligible",
                feedback={
                    "training_text": (
                        f"User: Explain feature {index}\n"
                        f"Assistant: Feature {index} uses the single gate."
                    )
                },
                provenance={"source": "http_task"},
            )
        )
    for index in range(2):
        experience.append(
            ExperienceRecord(
                task_id=f"core-rejected-{index}",
                objective=f"Wrong {index}",
                provider="local_transformers",
                model="local/qwen",
                execution_success=True,
                verifier_passed=False,
                verifier_status="failed",
                eligibility="ineligible",
                feedback={
                    "candidate_training_text": (
                        f"User: Wrong {index}\nAssistant: Incorrect {index}."
                    ),
                    "human_feedback": {"passed": False},
                },
            )
        )


def test_neural_core_status_and_versions_are_read_only(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    try:
        with TestClient(app) as client:
            app.state.rate_limiter.reset()
            response = client.get("/api/v1/neural-core/status")
            assert response.status_code == 200, response.text
            status = response.json()
            assert status["architecture"]["vocab_size"] == 259
            assert "gated_recurrent_ssm" in status["architecture_components"]
            assert "sparse_moe" in status["architecture_components"]
            assert "value_head" in status["architecture_components"]
            assert status["activation_enabled"] is False
            assert status["activated"] is False
            assert status["promoted"] is False
            assert status["registry"]["versions_count"] == 0
            assert status["corpus"]["training_examples"] == 0

            experience = client.app.state.container.experience_store
            _seed_experiences(experience)
            populated = client.get("/api/v1/neural-core/status").json()
            assert populated["corpus"]["available"] is True
            assert populated["corpus"]["training_examples"] == 8
            assert populated["corpus"]["value_examples"] == 10
            assert populated["corpus"]["by_origin"]["external_teacher"] == 4
            assert populated["corpus"]["by_origin"]["local_model"] == 4
            assert not (tmp_path / ".synapse" / "neural_core").exists()

            versions = client.get("/api/v1/neural-core/versions")
            assert versions.status_code == 200
            assert versions.json()["count"] == 0
            assert versions.json()["activated"] is False
            missing = client.get("/api/v1/neural-core/versions/core_missing")
            assert missing.status_code == 404
            weights = client.get("/api/v1/neural-core/weights")
            assert weights.status_code == 200, weights.text
            assert weights.json()["available"] is False
            assert weights.json()["weight_summary"] is None
            assert weights.json()["activated"] is False
            missing_weights = client.get("/api/v1/neural-core/versions/core_missing/weights")
            assert missing_weights.status_code == 404
            assert not (tmp_path / ".synapse" / "neural_core").exists()
    finally:
        _cleanup(tmp_path)


def test_neural_core_train_requires_approval_and_creates_candidate(monkeypatch, tmp_path):
    pytest.importorskip("torch")
    _configure(monkeypatch, tmp_path)
    try:
        with TestClient(app) as client:
            app.state.rate_limiter.reset()
            _seed_experiences(client.app.state.container.experience_store)
            service = client.app.state.container.invocation_service
            manager = service.capability_manager
            manager.revoke("model:train")
            try:
                denied = client.post(
                    "/api/v1/neural-core/train",
                    params={"steps": 1, "max_examples": 8},
                    headers={"Idempotency-Key": "core-train-denied"},
                )
                assert denied.status_code == 403
                assert "model:train" in str(denied.json()["detail"]["error"])
            finally:
                manager.grant("model:train")

            pending = client.post(
                "/api/v1/neural-core/train",
                params={"steps": 1, "max_examples": 8},
                headers={"Idempotency-Key": "core-train-1"},
            )
            assert pending.status_code == 403, pending.text
            detail = pending.json()["detail"]
            assert detail["status"] == "approval_required"
            approval_id = detail["approval_id"]
            assert client.get("/api/v1/neural-core/versions").json()["count"] == 0

            assert service.approvals.approve(approval_id) is not None
            trained = client.post(
                "/api/v1/neural-core/train",
                params={
                    "steps": 1,
                    "max_examples": 8,
                    "approval_id": approval_id,
                },
                headers={"Idempotency-Key": "core-train-1"},
            )
            assert trained.status_code == 200, trained.text
            payload = trained.json()
            result = payload["result"]
            assert result["status"] == "completed"
            assert result["trained"] is True
            assert result["activated"] is False
            assert result["promoted"] is False
            assert result["changes_base_weights"] is False
            assert result["parameter_count"] > 0
            version_id = result["version_id"]
            assert payload["invocation_receipt"]["action_name"] == "train"
            assert payload["invocation_receipt"]["action_type"] == "neural_core"

            status = client.get("/api/v1/neural-core/status").json()
            assert status["registry"]["versions_count"] == 1
            assert status["registry"]["latest_version"] == version_id
            assert status["registry"]["latest_candidate"]["activated"] is False
            assert status["activated"] is False
            versions = client.get("/api/v1/neural-core/versions").json()
            assert versions["count"] == 1
            manifest_response = client.get(f"/api/v1/neural-core/versions/{version_id}")
            assert manifest_response.status_code == 200
            manifest = manifest_response.json()
            assert manifest["status"] == "candidate"
            assert manifest["activated"] is False
            assert manifest["promoted"] is False
            assert manifest["owner_approved"] is True
            assert manifest["validation_before"]["loss"] is not None
            assert manifest["validation_after"]["loss"] is not None

            replay = client.post(
                "/api/v1/neural-core/train",
                params={
                    "steps": 1,
                    "max_examples": 8,
                    "approval_id": approval_id,
                },
                headers={"Idempotency-Key": "core-train-1"},
            )
            assert replay.status_code == 200
            assert replay.json()["invocation_receipt"]["duplicate"] is True
            assert replay.json()["result"]["version_id"] == version_id
            assert client.get("/api/v1/neural-core/versions").json()["count"] == 1
    finally:
        _cleanup(tmp_path)


def test_neural_core_self_improve_requires_approval_and_uses_own_weights(monkeypatch, tmp_path):
    pytest.importorskip("torch")
    _configure(monkeypatch, tmp_path)
    try:
        with TestClient(app) as client:
            app.state.rate_limiter.reset()
            _seed_experiences(client.app.state.container.experience_store)
            service = client.app.state.container.invocation_service
            manager = service.capability_manager

            pending_train = client.post(
                "/api/v1/neural-core/train",
                params={"steps": 1, "max_examples": 8},
                headers={"Idempotency-Key": "core-self-seed-train-1"},
            )
            assert pending_train.status_code == 403, pending_train.text
            train_approval = pending_train.json()["detail"]["approval_id"]
            assert service.approvals.approve(train_approval) is not None
            seeded = client.post(
                "/api/v1/neural-core/train",
                params={
                    "steps": 1,
                    "max_examples": 8,
                    "approval_id": train_approval,
                },
                headers={"Idempotency-Key": "core-self-seed-train-1"},
            )
            assert seeded.status_code == 200, seeded.text
            first_id = seeded.json()["result"]["version_id"]

            weights = client.get("/api/v1/neural-core/weights")
            assert weights.status_code == 200, weights.text
            initial_weights = weights.json()
            assert initial_weights["available"] is True
            assert initial_weights["version_id"] == first_id
            assert initial_weights["activated"] is False
            assert initial_weights["weight_summary"]["parameter_count"] > 0
            assert len(initial_weights["weight_summary"]["weight_sha256"]) == 64
            assert initial_weights["weight_update"]["weights_changed"] is True
            specific = client.get(f"/api/v1/neural-core/versions/{first_id}/weights")
            assert specific.status_code == 200
            assert specific.json()["version_id"] == first_id

            manager.revoke("model:train")
            try:
                denied = client.post(
                    "/api/v1/neural-core/self-improve",
                    params={"steps": 1, "max_examples": 8, "learning_rate": 0.003},
                    headers={"Idempotency-Key": "core-self-improve-denied"},
                )
                assert denied.status_code == 403
                assert "model:train" in str(denied.json()["detail"]["error"])
            finally:
                manager.grant("model:train")

            params = {"steps": 1, "max_examples": 8, "learning_rate": 0.003}
            pending = client.post(
                "/api/v1/neural-core/self-improve",
                params=params,
                headers={"Idempotency-Key": "core-self-improve-1"},
            )
            assert pending.status_code == 403, pending.text
            detail = pending.json()["detail"]
            assert detail["status"] == "approval_required"
            approval_id = detail["approval_id"]
            assert client.get("/api/v1/neural-core/versions").json()["count"] == 1

            assert service.approvals.approve(approval_id) is not None
            improved = client.post(
                "/api/v1/neural-core/self-improve",
                params={**params, "approval_id": approval_id},
                headers={"Idempotency-Key": "core-self-improve-1"},
            )
            assert improved.status_code == 200, improved.text
            payload = improved.json()
            result = payload["result"]
            assert result["status"] == "completed"
            second_id = result["version_id"]
            assert second_id != first_id
            assert result["base_version"] == first_id
            assert result["weight_update"]["weights_changed"] is True
            assert result["weight_update"]["changed_tensors"] > 0
            assert result["activated"] is False
            assert result["promoted"] is False
            details = result["self_improvement"]
            assert details["base_version"] == first_id
            assert details["candidate_version"] == second_id
            assert details["improved"] == result["validation_loss_improved"]
            assert details["parent_checkpoint_unchanged"] is True
            assert details["changes_active_weights"] is False
            assert details["in_place_edit"] is False
            assert details["activated"] is False
            assert details["promoted"] is False
            assert payload["invocation_receipt"]["action_name"] == "self_improve"
            assert payload["invocation_receipt"]["action_type"] == "neural_core"

            manifest = client.get(f"/api/v1/neural-core/versions/{second_id}")
            assert manifest.status_code == 200
            manifest_data = manifest.json()
            assert manifest_data["base_version"] == first_id
            assert manifest_data["base_checkpoint_sha256"]
            assert manifest_data["weight_update"]["weights_changed"] is True
            assert manifest_data["activated"] is False
            assert manifest_data["promoted"] is False
            latest_weights = client.get("/api/v1/neural-core/weights").json()
            assert latest_weights["version_id"] == second_id
            assert latest_weights["base_version"] == first_id
            assert latest_weights["weight_update"]["weights_changed"] is True
            parent_weights = client.get(f"/api/v1/neural-core/versions/{first_id}/weights")
            assert parent_weights.status_code == 200
            assert parent_weights.json()["version_id"] == first_id
            assert parent_weights.json()["activated"] is False
            versions = client.get("/api/v1/neural-core/versions").json()
            assert versions["count"] == 2
            assert versions["activated"] is False
            status = client.get("/api/v1/neural-core/status").json()
            assert status["own_weight_access"]["in_place_weight_edit"] is False
            assert status["own_weight_access"]["activation_enabled"] is False
            assert status["activated"] is False and status["promoted"] is False

            replay = client.post(
                "/api/v1/neural-core/self-improve",
                params={**params, "approval_id": approval_id},
                headers={"Idempotency-Key": "core-self-improve-1"},
            )
            assert replay.status_code == 200
            assert replay.json()["invocation_receipt"]["duplicate"] is True
            assert replay.json()["result"]["version_id"] == second_id
            assert client.get("/api/v1/neural-core/versions").json()["count"] == 2
    finally:
        _cleanup(tmp_path)
