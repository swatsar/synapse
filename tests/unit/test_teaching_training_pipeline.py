"""Unit tests for the gated teaching-session -> candidate training pipeline."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from synapse.development import (
    DevelopmentVectorStore,
    TeachingTrainingPipeline,
    UserDevelopmentVector,
    workspace_id_for,
)
from synapse.development.examination import ExaminationResult
from synapse.learning import TeachingSession

pytestmark = pytest.mark.unit


@dataclass
class _Evidence:
    status: str = "completed"
    promotion_status: str = "promoted"
    promotion_gate: str = "passed"
    adapter_path: str = "adapter"
    holdout_loss_before: float = 1.2
    holdout_loss_after: float = 1.0
    behavioral_probes: int = 2
    behavioral_passed_before: int = 0
    behavioral_passed_after: int = 2

    def to_dict(self):
        return {
            "status": self.status,
            "promotion_status": self.promotion_status,
            "promotion_gate": self.promotion_gate,
            "adapter_path": self.adapter_path,
            "holdout_loss_before": self.holdout_loss_before,
            "holdout_loss_after": self.holdout_loss_after,
            "behavioral_probes": self.behavioral_probes,
            "behavioral_passed_before": self.behavioral_passed_before,
            "behavioral_passed_after": self.behavioral_passed_after,
        }


def _vector(root: Path, *, allow_training: bool = True) -> None:
    vector = UserDevelopmentVector(owner_id="u1", workspace_id=workspace_id_for(root))
    vector.training_permissions = {"allow_training": allow_training, "require_explicit_consent": True}
    store = DevelopmentVectorStore(root / ".synapse" / "development.sqlite3")
    try:
        store.save(vector)
    finally:
        store.close()


def _session(*, rights: str = "distillation") -> TeachingSession:
    session = TeachingSession(
        session_id="ts_test_session",
        student_model="qwen-1.7b",
        teacher_id="external",
        target_capability="fraction arithmetic",
        training_usage_rights=rights,
    )
    session.add_explanation("verified explanation")
    return session


def _exam(*, passed: bool = True) -> ExaminationResult:
    return ExaminationResult(
        examination_id="exam_test",
        session_id="ts_test_session",
        capability="fraction arithmetic",
        passed=passed,
        model_only_score=0.9 if passed else 0.2,
        assisted_score=0.9,
        teacher_dependency=0.0,
        baseline=None,
        holdout_count=3,
        independent_evidence_count=1,
    )


def _base_model(root: Path) -> Path:
    path = root / "frozen-base"
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_pipeline_creates_candidate_and_updates_vector(tmp_path):
    _vector(tmp_path)
    calls: list[dict] = []

    def trainer(**kwargs):
        calls.append(kwargs)
        return _Evidence()

    result = TeachingTrainingPipeline(tmp_path, trainer=trainer).run(
        _session(),
        examination=_exam(),
        base_model=_base_model(tmp_path),
        owner_approved=True,
        owner_id="u1",
    )
    assert result.status == "completed"
    assert result.promotion_status == "promoted"
    assert result.records_generated == 1
    assert result.records_accepted == 1
    assert result.snapshot_id.startswith("ds_")
    assert calls and calls[0]["steps"] == 1
    assert calls[0]["base_model"].name == "frozen-base"

    store = DevelopmentVectorStore(tmp_path / ".synapse" / "development.sqlite3")
    try:
        vector = store.get_latest_for_owner("u1", workspace_id_for(tmp_path))
        assert vector is not None
        cap = next(c for c in vector.capability_graph.nodes.values() if c.name == "model_training")
        assert cap.status.value == "active"
        exam_cap = next(
            c for c in vector.capability_graph.nodes.values()
            if c.name == "fraction arithmetic"
        )
        assert exam_cap.measured_performance == 1.0
    finally:
        store.close()


def test_pipeline_requires_owner_approval(tmp_path):
    _vector(tmp_path)
    result = TeachingTrainingPipeline(tmp_path, trainer=lambda **kwargs: _Evidence()).run(
        _session(),
        examination=_exam(),
        base_model=_base_model(tmp_path),
        owner_approved=False,
        owner_id="u1",
    )
    assert result.status == "blocked"
    assert "owner_approval_required" in result.blockers


def test_pipeline_requires_passing_examination_and_rights(tmp_path):
    _vector(tmp_path)
    pipeline = TeachingTrainingPipeline(tmp_path, trainer=lambda **kwargs: _Evidence())
    failed_exam = pipeline.run(
        _session(),
        examination=_exam(passed=False),
        base_model=_base_model(tmp_path),
        owner_approved=True,
        owner_id="u1",
    )
    assert "independent_examination_not_passed" in failed_exam.blockers

    no_rights = pipeline.run(
        _session(rights="none"),
        examination=_exam(),
        base_model=_base_model(tmp_path),
        owner_approved=True,
        owner_id="u1",
    )
    assert no_rights.status == "blocked"
    assert "no_verified_experience_with_usage_rights" in no_rights.blockers


def test_pipeline_requires_owner_permission(tmp_path):
    _vector(tmp_path, allow_training=False)
    result = TeachingTrainingPipeline(tmp_path, trainer=lambda **kwargs: _Evidence()).run(
        _session(),
        examination=_exam(),
        base_model=_base_model(tmp_path),
        owner_approved=True,
        owner_id="u1",
    )
    assert "training_not_allowed_by_owner" in result.blockers


def test_pipeline_reports_trainer_failure_without_promotion(tmp_path):
    _vector(tmp_path)

    def failing_trainer(**kwargs):
        raise RuntimeError("preflight blocked")

    result = TeachingTrainingPipeline(tmp_path, trainer=failing_trainer).run(
        _session(),
        examination=_exam(),
        base_model=_base_model(tmp_path),
        owner_approved=True,
        owner_id="u1",
    )
    assert result.status == "failed"
    assert result.promotion_status == "not_promoted"
    assert "preflight blocked" in result.error
