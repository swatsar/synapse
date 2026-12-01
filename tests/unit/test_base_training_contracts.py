"""P1.6 contracts: dataset consent, CPU preflight, safe JSON normalization."""
import json

import pytest

from synapse.api.coding import CodingContractError, parse_proposal
from synapse.training.base_training import (
    CuratedSample, build_dataset_manifest,
)
from synapse.training.cpu_preflight import check_cpu_training_preflight

pytestmark = pytest.mark.unit


def _sample(objective, response, split="train"):
    return CuratedSample(objective, response, "general", "first_party",
                         "explicit_first_party", split)


def test_dataset_manifest_requires_consent_and_disjoint_splits():
    samples = [_sample("a", "1"), _sample("b", "2", "holdout")]
    manifest = build_dataset_manifest(samples)
    assert manifest["consent"] == "explicit_first_party"
    assert manifest["sample_count"] == 2
    assert not set(manifest["split_digests"]["train"]) & set(
        manifest["split_digests"]["holdout"]
    )
    bad = CuratedSample("c", "3", "general", "unknown", "no_consent", "train")
    with pytest.raises(ValueError, match="consent"):
        build_dataset_manifest([bad])
    with pytest.raises(ValueError, match="duplicate or near-identical"):
        build_dataset_manifest([_sample("d", "4"), _sample("d", "4", "holdout")])


def test_preflight_blocks_missing_model_and_reports_limits(tmp_path):
    report = check_cpu_training_preflight(model_path=tmp_path / "missing")
    assert not report.ready
    assert "model_weights_not_found" in report.blockers
    assert any("best-effort" in item for item in report.limitations)


def test_single_json_fence_is_accepted_but_prose_is_not():
    payload = {
        "changes": [{"path": "x.py", "updated_content": "x = 1"}],
        "expected_effects": ["ok"],
        "justification": ["source"],
        "acceptance_criteria": ["pass"],
    }
    assert parse_proposal(json.dumps(payload))["changes"][0]["path"] == "x.py"
    assert parse_proposal("```json\n" + json.dumps(payload) + "\n```")["changes"][0]["path"] == "x.py"
    with pytest.raises(CodingContractError):
        parse_proposal("Here is the fix:\n```json\n" + json.dumps(payload) + "\n```")
    with pytest.raises(CodingContractError):
        parse_proposal("```json\n" + json.dumps(payload) + "\n```\n```json\n{}\n```")
    with pytest.raises(CodingContractError):
        parse_proposal("```json\n{not json}\n```")
