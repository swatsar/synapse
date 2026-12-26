"""Anti-forgetting probe uses real gradients and honestly scoped evidence."""
import pytest

from synapse.models.anti_forgetting import run_replay_experiment

pytestmark = pytest.mark.unit


def test_two_stage_experiment_produces_real_weight_changes():
    report = run_replay_experiment(seed=3, steps=10)
    assert report.with_replay[0].weights_hash != report.with_replay[1].weights_hash
    assert report.without_replay[0].weights_hash != report.without_replay[1].weights_hash
    assert report.evidence["not_qwen_evidence"] is True
    assert 0.0 <= report.retention_with_replay <= 1.0
    assert 0.0 <= report.retention_without_replay <= 1.0
