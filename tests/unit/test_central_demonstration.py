"""Unit tests for the section-60 first vertical slice (no activation, not central proof)."""

from __future__ import annotations

import pytest

from synapse.development.central import demonstrate_central, retention_decision
from synapse.development.examination import ExaminationResult
from synapse.learning import TeachingSession

pytestmark = pytest.mark.unit


def _session():
    s = TeachingSession(
        session_id="ts_central",
        student_model="qwen-1.7b",
        teacher_id="deterministic_teacher",
        target_capability="fraction_verdict",
        training_usage_rights="synthetic_training_data",
        user_development_objective="retain A while learning B",
        learning_objective="retain A while learning B",
    )
    s.add_question("What is the verdict?", author="student")
    s.add_explanation('{"correct": true}', source="deterministic_teacher", objective="x")
    s.add_independent_evidence("recomputed", source="deterministic_validator", passed=True)
    return s


def _exam(passed=True):
    return ExaminationResult(
        examination_id="exam_central",
        session_id="ts_central",
        capability="fraction_verdict",
        passed=passed,
        model_only_score=0.9,
        assisted_score=0.9,
        teacher_dependency=0.0,
        baseline=0.0,
        holdout_count=3,
        independent_evidence_count=1,
    )


def test_retention_decision_pure():
    r = retention_decision(
        baseline_score=0.5,
        candidate_score=0.7,
        previous_capability_baseline=0.6,
        previous_capability_candidate=0.6,
    )
    assert r["new_capability_gain"] == 0.2 and r["acquired_new_meaningful"] is True
    assert r["retained_previous"] is True and r["decision"] == "retained"
    assert r["activated"] is False and r["promoted"] is False

    reg = retention_decision(
        baseline_score=0.5,
        candidate_score=0.7,
        previous_capability_baseline=0.6,
        previous_capability_candidate=0.4,
    )
    assert reg["retained_previous"] is False and reg["decision"] == "regression"

    weak = retention_decision(
        baseline_score=0.5,
        candidate_score=0.51,
        previous_capability_baseline=0.6,
        previous_capability_candidate=0.6,
    )
    assert weak["decision"] == "not_established"


def test_demonstrate_central_vertical_slice_no_activation(tmp_path):
    base = tmp_path / "frozen-base"
    base.mkdir()
    captured: dict = {}

    def trainer(**kwargs):
        captured.update(kwargs)
        return {
            "status": "completed",
            "adapter_path": str(tmp_path / "candidate"),
            "promotion_status": "promoted",
            "promotion_gate": "holdout_loss_and_no_behavioral_regression",
            "snapshot_id": "ds_x",
            "holdout_loss_before": 1.0,
            "holdout_loss_after": 0.9,
            "blockers": [],
        }

    out = demonstrate_central(
        tmp_path,
        base,
        session=_session(),
        examination=_exam(True),
        objective="retain fraction verdicts while learning divisibility",
        baseline_score=0.5,
        candidate_score=0.7,
        previous_capability_baseline=0.6,
        previous_capability_candidate=0.6,
        steps=1,
        require_gpu=False,
        owner_approved=True,
        trainer=trainer,
    )
    assert out["status"] == "completed"
    assert out["activated"] is False and out["promoted"] is False
    assert out["promotion_gate"] == "holdout_loss_and_no_behavioral_regression"

    chain = out["chain"]
    for key in (
        "user_objective",
        "development_vector_update",
        "capability_gap",
        "teacher_assisted_solution",
        "student_questions",
        "verified_experience",
        "approved_dataset",
        "real_training",
        "candidate_generation",
        "independent_examination",
        "previous_capability_evaluation",
        "retention_decision",
        "controlled_promotion",
    ):
        assert key in chain, key
    assert chain["student_questions"] == ["What is the verdict?"]
    assert str(chain["approved_dataset"]).startswith("ds_")  # real pipeline snapshot id
    assert chain["controlled_promotion"] == "not_activated"
    assert out["retention_decision"]["decision"] in ("retained", "not_established", "regression")
    assert "not proof" in out["note"]
    assert captured  # real pipeline invoked


def test_demonstrate_central_blocks_without_owner_and_failed_exam(tmp_path):
    base = tmp_path / "b"
    base.mkdir()

    blocked = demonstrate_central(
        tmp_path,
        base,
        session=_session(),
        examination=_exam(True),
        objective="x",
        baseline_score=0.5,
        candidate_score=0.6,
        previous_capability_baseline=0.5,
        previous_capability_candidate=0.5,
        owner_approved=False,
    )
    assert blocked["status"] == "blocked" and "owner_approval_required" in blocked["blockers"]
    assert blocked["activated"] is False

    def _trainer(**kwargs):  # should not be called when exam not passed
        raise AssertionError("trainer must not run when exam not passed")

    exam_fail = demonstrate_central(
        tmp_path,
        base,
        session=_session(),
        examination=_exam(False),
        objective="x",
        baseline_score=0.5,
        candidate_score=0.6,
        previous_capability_baseline=0.5,
        previous_capability_candidate=0.5,
        owner_approved=True,
        trainer=_trainer,
    )
    assert (
        exam_fail["status"] == "blocked"
        and "independent_examination_not_passed" in exam_fail["blockers"]
    )
