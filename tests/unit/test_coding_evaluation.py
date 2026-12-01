"""Coding harness evaluation must be deterministic and guard promotion."""
import pytest

from synapse.models.coding_evaluation import (
    DATASET_VERSION,
    TRAINING_DATASET_ID,
    TASKS,
    build_coding_report,
    run_harness_evaluation,
)
from synapse.models.regression_guardian import RegressionPolicy, decide

pytestmark = pytest.mark.unit


def test_harness_runs_real_deterministic_tasks(tmp_path):
    scores = run_harness_evaluation(tmp_path)
    assert {task.category for task in TASKS} <= set(scores)
    assert all(item["score"] == 1.0 for item in scores.values())
    assert all(item["dataset_id"] == DATASET_VERSION for item in scores.values())


def test_degraded_harness_loses_ast_and_patch_capability(tmp_path):
    baseline = run_harness_evaluation(tmp_path)
    degraded = run_harness_evaluation(tmp_path / "degraded-root", degraded=True)
    assert degraded["debugging"]["score"] == 0.0
    assert degraded["code_review"]["score"] == 0.0
    report = build_coding_report(report_id="degraded", baseline=baseline, candidate=degraded)
    policy = RegressionPolicy(
        required_categories=frozenset(baseline),
        promotion_requires_authorization=False,
    )
    decision = decide(report, policy)
    assert decision.status == "keep_candidate"
    assert "noncritical_regression_limit_exceeded" in decision.reasons


def test_critical_coding_regression_blocks_promotion(tmp_path):
    baseline = run_harness_evaluation(tmp_path)
    degraded = run_harness_evaluation(tmp_path / "critical-root", degraded=True)
    degraded["factual_reliability"] = dict(degraded["factual_reliability"])
    degraded["factual_reliability"]["score"] = 0.0
    report = build_coding_report(report_id="critical", baseline=baseline, candidate=degraded)
    policy = RegressionPolicy(
        required_categories=frozenset(baseline),
        promotion_requires_authorization=False,
    )
    decision = decide(report, policy)
    assert decision.status == "reject"
    assert "critical_category_regression" in decision.reasons


def test_training_and_holdout_datasets_are_disjoint(tmp_path):
    scores = run_harness_evaluation(tmp_path)
    report = build_coding_report(report_id="disjoint", baseline=scores, candidate=scores)
    assert report.training_dataset_ids == [TRAINING_DATASET_ID]
    assert report.holdout_dataset_ids == [DATASET_VERSION]
    assert not set(report.training_dataset_ids) & set(report.holdout_dataset_ids)
