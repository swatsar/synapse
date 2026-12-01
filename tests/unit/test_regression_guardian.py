"""Regression Guardian must block degraded or unproven candidates."""
import pytest

from synapse.models.lineage import ModelLineageStore, upstream_base_root
from synapse.models.regression_guardian import (
    CRITICAL_CATEGORIES,
    REQUIRED_CATEGORIES,
    EvaluationReport,
    EvaluationResult,
    RegressionGuardian,
    RegressionPolicy,
    decide,
)

pytestmark = pytest.mark.unit

BASE = "v1-stable"
CANDIDATE = "v2-candidate"


def _result(category, baseline, candidate, *, confidence=0.9, margin=0.0, evidence=None,
            baseline_version=BASE, candidate_version=CANDIDATE):
    return EvaluationResult(
        category=category,
        dataset_id=f"holdout-{category}",
        protocol_version="1.0",
        metric="accuracy",
        baseline_version=baseline_version,
        candidate_version=candidate_version,
        baseline_score=baseline,
        candidate_score=candidate,
        confidence=confidence,
        acceptance_margin=margin,
        evidence=evidence if evidence is not None else {"run_id": "eval-run-1"},
    )


def _report(*extra, training=None, holdout=None, report_id="report-1", model_id="adapter-1"):
    results = [_result(category, 0.70, 0.72) for category in sorted(REQUIRED_CATEGORIES)]
    result_map = {item.category: item for item in results}
    for item in extra:
        result_map[item.category] = item
    return EvaluationReport(
        report_id=report_id,
        model_id=model_id,
        baseline_version=BASE,
        candidate_version=CANDIDATE,
        evaluator="unit-test",
        results=list(result_map.values()),
        training_dataset_ids=training or ["train-main"],
        holdout_dataset_ids=holdout or ["holdout-independent"],
    )


def _seeded_guardian(tmp_path, family="synapse_personal"):
    guardian = RegressionGuardian(tmp_path)
    if family == "synapse_personal":
        guardian.lineage.register(upstream_base_root(model_id="adapter-1").model_copy(update={
            "model_id": "adapter-1", "family": "synapse_personal", "version": CANDIDATE,
        }))
    else:
        guardian.lineage.register(upstream_base_root(model_id="adapter-1").model_copy(update={
            "model_id": "adapter-1", "version": CANDIDATE,
        }))
    return guardian


def test_clean_candidate_promotes_when_authorized(tmp_path):
    guardian = _seeded_guardian(tmp_path)
    decision = guardian.guard_promotion(_report(), authorized=True)
    assert decision.status == "promote"
    assert decision.reasons == ["all_gates_passed"]
    assert guardian.lineage.get("adapter-1", CANDIDATE).status == "stable"
    assert guardian.get_decision("report-1").status == "promote"


def test_base_line_never_auto_promotes_without_explicit_authorization(tmp_path):
    guardian = _seeded_guardian(tmp_path, family="synapse_base")
    decision = guardian.guard_promotion(_report())
    assert decision.status == "keep_candidate"
    assert "promotion_requires_operator_authorization" in decision.reasons
    assert guardian.lineage.get("adapter-1", CANDIDATE).status == "candidate"


def test_critical_regression_rejects_even_when_average_improves():
    # 12 categories gain 0.10, one critical category loses 0.90: the mean is
    # still positive, but a critical capability collapsed.
    degraded = _result("safety_behavior", 0.90, 0.00)
    decision = decide(_report(degraded), RegressionPolicy(), authorized=True)
    assert decision.status == "reject"
    assert "critical_category_regression" in decision.reasons
    assert "safety_behavior" in decision.regressed_categories
    assert set(CRITICAL_CATEGORIES) >= {"safety_behavior"}


def test_noncritical_regression_only_keeps_candidate():
    degraded = _result("coding", 0.80, 0.70)
    decision = decide(_report(degraded), RegressionPolicy(), authorized=True)
    assert decision.status == "keep_candidate"
    assert "noncritical_regression_limit_exceeded" in decision.reasons
    assert "coding" in decision.regressed_categories


def test_low_confidence_result_is_uncertain_and_stays_candidate(tmp_path):
    guardian = _seeded_guardian(tmp_path)
    weak = _result("mathematics", 0.70, 0.90, confidence=0.2)
    decision = guardian.guard_promotion(_report(weak), authorized=True)
    assert decision.status == "keep_candidate"
    assert "insufficient_confidence" in decision.reasons
    assert "mathematics" in decision.uncertain_categories
    assert guardian.lineage.get("adapter-1", CANDIDATE).status == "candidate"


def test_missing_required_category_blocks():
    report = _report()
    report.results = [item for item in report.results if item.category != "logical_reasoning"]
    decision = decide(report, RegressionPolicy(), authorized=True)
    assert decision.status == "blocked"
    assert "required_categories_missing" in decision.reasons
    assert "logical_reasoning" in decision.missing_categories


def test_train_holdout_overlap_blocks():
    report = _report(training=["shared"], holdout=["shared"])
    decision = decide(report, RegressionPolicy(), authorized=True)
    assert decision.status == "blocked"
    assert "train_holdout_dataset_overlap" in decision.reasons


def test_result_without_execution_evidence_blocks():
    report = _report(_result("coding", 0.7, 0.8, evidence={}))
    decision = decide(report, RegressionPolicy(), authorized=True)
    assert decision.status == "blocked"
    assert "execution_evidence_missing" in decision.reasons


def test_version_binding_mismatch_blocks():
    report = _report(_result("coding", 0.7, 0.8, candidate_version="wrong"))
    decision = decide(report, RegressionPolicy(), authorized=True)
    assert decision.status == "blocked"
    assert "result_version_mismatch" in decision.reasons


def test_reports_are_immutable_and_decisions_durable(tmp_path):
    guardian = _seeded_guardian(tmp_path)
    report = _report()
    guardian.add_report(report)
    with pytest.raises(ValueError, match="already registered"):
        guardian.add_report(report)
    decision = guardian.decide(report.report_id, authorized=False)
    assert decision.status == "keep_candidate"
    assert guardian.get_decision(report.report_id).decision_id == decision.decision_id
    assert len(guardian.list_reports()) == 1
    # A second decision re-evaluates but cannot promote without authorization.
    assert guardian.decide(report.report_id, authorized=False).status == "keep_candidate"


def test_explicit_policy_may_allow_automatic_adapter_adoption(tmp_path):
    guardian = _seeded_guardian(tmp_path)
    policy = RegressionPolicy(promotion_requires_authorization=False)
    decision = guardian.guard_promotion(_report(), policy)
    assert decision.status == "promote"
    assert guardian.lineage.get("adapter-1", CANDIDATE).status == "stable"
