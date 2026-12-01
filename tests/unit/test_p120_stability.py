"""P1.20 unit tests: threshold stability aggregation, no model load."""
import asyncio
import hashlib
import json
from itertools import combinations

import pytest

from synapse.learning.p117_exam import exam_manifest, generate_exam, seal_exam_manifest
from synapse.learning import p120_stability

from synapse.learning.p120_stability import (
    PROTOCOL_VERSION, SEEDS, stability_verdict, summarize_thresholds,
)

pytestmark = pytest.mark.unit


def test_summarize_thresholds():
    r = summarize_thresholds([2.0, 1.0, 3.0])
    assert r["n"] == 3 and r["min"] == 1.0 and r["max"] == 3.0
    assert r["median"] == 2.0 and r["spread"] == 2.0
    with pytest.raises(ValueError):
        summarize_thresholds([])


def test_stability_verdict():
    r = stability_verdict([0.78, 0.80, 0.81], 0.575, 0.738)
    assert r["all_beat_base"] is True
    assert r["all_beat_generative"] is True
    r2 = stability_verdict([0.70, 0.80], 0.575, 0.738)
    assert r2["all_beat_generative"] is False


def test_no_exam_tuning_in_contract():
    assert "exam" not in PROTOCOL_VERSION


@pytest.mark.parametrize("payload", ['{"protocol": "p120-threshold-stability-v1"}', '[1]'])
def test_report_rejects_unverified_evidence(monkeypatch, tmp_path, payload):
    from synapse.api.routes.tools_platform import p120_report

    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    evidence_dir = tmp_path / ".synapse" / "models"
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "p120_threshold_stability.json").write_text(payload, encoding="utf-8")
    assert asyncio.run(p120_report())["status"] == "not_available"


def test_obsolete_protocol_evidence_not_exposed_via_http(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from synapse.api.app import app

    seeds = list(SEEDS)
    # Every field is valid for the current contract; only the protocol is obsolete.
    # A protocol-blind route would expose this as "available".
    evidence = {
        "protocol": "p120-threshold-stability-v1",
        "seeds": seeds,
        "baseline": {"synthetic": "baseline"},
        "splits": [{"seed": seed} for seed in seeds],
        "pairwise_overlap": [
            {
                "left_seed": left,
                "right_seed": right,
                "expression_overlap": 0,
                "operand_overlap": 0,
                "hash_overlap": 0,
            }
            for left, right in combinations(seeds, 2)
        ],
        "threshold_summary": {"synthetic": "threshold"},
        "stability": {"synthetic": "stability"},
        "verification": {
            "base_files_verified": True,
            "adapter_files_verified": True,
            "frozen_adapter_applied": True,
            "activation_unchanged": True,
            "base_revision": "synthetic-revision",
            "base_tree_sha256": "synthetic-base-tree",
            "adapter_tree_sha256": "synthetic-adapter-tree",
            "exam_dataset_sha256": "synthetic-dataset",
            "exam_seal_sha256": "synthetic-seal",
            "input_files_sha256": "synthetic-inputs",
            "exam_inference_performed": False,
        },
        "training_performed": False,
        "adapter_activated": False,
        "learning_gain_verified": False,
    }

    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    evidence_dir = tmp_path / ".synapse" / "models"
    evidence_dir.mkdir(parents=True)
    (evidence_dir / "p120_threshold_stability.json").write_text(
        json.dumps(evidence), encoding="utf-8"
    )

    response = TestClient(app).get("/api/v1/platform/learning/p120-report")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "not_available"
    assert "baseline" not in body and "verification" not in body


def test_prepare_calibration_splits_rejects_reused_cases(monkeypatch, tmp_path):
    from synapse.learning.p119_calibration_set import build_excluded_operands, generate_calibration_set

    sealed = tmp_path / "exam.json"
    seal_exam_manifest(exam_manifest(generate_exam()), path=sealed)
    splits, audits, pairwise = p120_stability.prepare_calibration_splits(sealed)
    assert len(splits) == len(audits) == 4
    assert len(pairwise) == 6
    assert all(row["operand_overlap"] == row["expression_overlap"] == row["hash_overlap"] == 0
               for row in pairwise)

    original = generate_calibration_set(excluded_operands=build_excluded_operands(sealed))
    monkeypatch.setattr(p120_stability, "generate_calibration_set", lambda **_: original)
    with pytest.raises(ValueError, match="calibration seeds .* overlap"):
        p120_stability.prepare_calibration_splits(sealed)


def test_frozen_weights_must_match_manifest_and_have_no_extra_files(tmp_path):
    weights = tmp_path / "adapter_model.safetensors"
    weights.write_bytes(b"frozen")
    manifest = {weights.name: hashlib.sha256(b"frozen").hexdigest()}
    p120_stability.verify_frozen_files(tmp_path, manifest)

    weights.write_bytes(b"modified")
    with pytest.raises(ValueError, match="checksum mismatch"):
        p120_stability.verify_frozen_files(tmp_path, manifest)

    (tmp_path / "other.safetensors").touch()
    with pytest.raises(ValueError, match="files differ"):
        p120_stability.verify_frozen_files(tmp_path, manifest)


def test_required_adapter_rejects_base_fallback(monkeypatch, tmp_path):
    from synapse.llm.local_model import LocalModelUnavailable, LocalTransformersProvider

    provider = LocalTransformersProvider(tmp_path, device="cpu", adapter_path=tmp_path / "adapter")
    monkeypatch.setattr(provider, "_load", lambda: (object(), object()))
    with pytest.raises(LocalModelUnavailable, match="adapter was not applied"):
        provider.load_required_adapter()
