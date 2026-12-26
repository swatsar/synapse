"""Model governance against the real local artifacts, not fabricated weights.

These tests skip when the operator has not downloaded a checkpoint or produced
a LoRA adapter on this machine. When the artifacts exist, the assertions use
their real manifests, checksums and measured holdout loss.
"""
import json
from pathlib import Path

import pytest

from synapse.models.lineage import ModelLineageStore, from_adapter_manifest, upstream_base_root
from synapse.models.regression_guardian import (
    EvaluationReport,
    EvaluationResult,
    RegressionGuardian,
)

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ADAPTERS = _REPO_ROOT / ".synapse" / "adapters"
_MODEL_ROOT = _REPO_ROOT / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"


def _real_promoted_manifest():
    if not _ADAPTERS.is_dir():
        return None
    for adapter in sorted(_ADAPTERS.iterdir()):
        manifest_path = adapter / "training_manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if payload.get("promotion_status") == "promoted":
            payload["adapter_path"] = str(adapter)
            return payload
    return None


def test_real_adapter_manifest_enters_personal_lineage(tmp_path):
    manifest = _real_promoted_manifest()
    if manifest is None:
        pytest.skip("no real promoted LoRA adapter on this machine")
    record = from_adapter_manifest(manifest, owner_id="owner-1", tenant_id="tenant-1")
    assert record.family == "synapse_personal"
    assert record.origin == "synapse_trained_adapter"
    assert record.owner_id == "owner-1"
    assert record.tenant_id == "tenant-1"
    assert record.artifact_checksums["adapter_model.safetensors"] == manifest["adapter_hash"]
    assert (Path(record.checkpoint_path) / "adapter_config.json").is_file()
    assert record.training_config["steps"] == manifest["steps"]

    store = ModelLineageStore(tmp_path)
    store.register(record)
    assert store.list(family="synapse_personal")[0].model_id == record.model_id


def test_single_real_holdout_metric_cannot_promote(tmp_path):
    """A trainer manifest is evidence of training, not a full evaluation report."""
    manifest = _real_promoted_manifest()
    if manifest is None or manifest.get("holdout_loss_before") is None:
        pytest.skip("no real adapter with holdout measurements on this machine")
    guardian = RegressionGuardian(tmp_path)
    record = from_adapter_manifest(manifest, owner_id="owner-1")
    guardian.lineage.register(record)

    report = EvaluationReport(
        report_id="real-manifest-only",
        model_id=record.model_id,
        baseline_version=record.parent_version,
        candidate_version=record.version,
        evaluator="real_trainer_manifest",
        results=[EvaluationResult(
            category="previously_learned_user_tasks",
            dataset_id=manifest["snapshot_id"],
            protocol_version="1.0",
            metric="causal_lm_loss",
            baseline_version=record.parent_version,
            candidate_version=record.version,
            baseline_score=float(manifest["holdout_loss_before"]),
            candidate_score=float(manifest["holdout_loss_after"]),
            direction="lower",
            evidence={
                "run_id": manifest["run_id"],
                "snapshot_id": manifest["snapshot_id"],
                "source": "training_manifest.json",
            },
        )],
        training_dataset_ids=[manifest["snapshot_id"]],
        holdout_dataset_ids=[f'{manifest["snapshot_id"]}:holdout'],
    )
    decision = guardian.guard_promotion(report, authorized=True)
    assert decision.status == "blocked"
    assert "required_categories_missing" in decision.reasons
    # Real training evidence must not silently become a stable version.
    assert guardian.lineage.get(record.model_id, record.version).status == "candidate"


def test_upstream_base_root_records_real_checksums_and_stays_candidate(tmp_path):
    if not (_MODEL_ROOT / "config.json").is_file():
        pytest.skip("no real local base checkpoint on this machine")
    record = upstream_base_root(checkpoint_path=_MODEL_ROOT)
    assert record.origin == "upstream_open_weights"
    assert record.status == "candidate"
    assert record.license == "Apache-2.0"
    assert "config.json" in record.artifact_checksums
    assert record.provenance["evidence"]["total_bytes"] > 0
    assert record.provenance["evidence"]["files"]["model.safetensors"] > 0

    store = ModelLineageStore(tmp_path)
    store.register(record)
    assert store.list(family="synapse_base")[0].model_id == record.model_id


def test_http_exposes_read_only_governance_view(tmp_path, monkeypatch):
    """The HTTP surface must be observable without adding a promotion button."""
    from fastapi.testclient import TestClient

    from synapse.api.app import app
    from synapse.models.lineage import upstream_base_root

    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    record = upstream_base_root(checkpoint_path=tmp_path / "missing")
    ModelLineageStore(tmp_path).register(record)

    with TestClient(app) as client:
        response = client.get("/api/v1/platform/models/lineage")
        assert response.status_code == 200
        payload = response.json()
        assert payload["protocol_version"] == "1.0"
        assert any(item["model_id"] == record.model_id for item in payload["records"])
        assert all(item["status"] == "candidate" for item in payload["records"])

        detail = client.get(
            f"/api/v1/platform/models/lineage/{record.model_id}/{record.version}"
        )
        assert detail.status_code == 200
        assert detail.json()["origin"] == "upstream_open_weights"

        evaluations = client.get("/api/v1/platform/models/evaluations")
        assert evaluations.status_code == 200
        assert evaluations.json()["policy"]["policy_version"] == "1.0"
        assert client.get("/api/v1/platform/models/evaluations/nope").status_code == 404

        # No mutating route exists on the governance surface.
        assert client.post("/api/v1/platform/models/lineage", json={}).status_code in {404, 405}
