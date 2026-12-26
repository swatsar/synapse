"""§60 first vertical slice: one controlled, independently checked chain.

User objective → Development Vector update → Capability Gap → teacher-assisted
solution → student questions → verified experience → approved dataset → real
(LoRA) training → candidate → independent examination → previous-capability
evaluation → **retention decision** → **controlled promotion / rejection**.

Built on existing `TeachingSession` + `independent_examine` +
`TeachingTrainingPipeline` (no duplication). **No adapter is activated; no
promotion happens here.** Owner `--owner-approved` required. Central scientific
hypothesis is NOT claimed proven; retention is a decision on measured numbers.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.development.integration import workspace_id_for
from synapse.development.models import UserDevelopmentVector
from synapse.development.pipeline import TeachingTrainingPipeline
from synapse.development.storage import DevelopmentVectorStore
from synapse.learning.sessions import TeachingSession

__all__ = ["demonstrate_central", "retention_decision"]

PROTOCOL_VERSION = "central-slice-1.0"


def retention_decision(
    *,
    baseline_score: float,
    candidate_score: float,
    previous_capability_baseline: float,
    previous_capability_candidate: float,
    allowed_regression: float = 0.0,
    min_meaningful_delta: float = 0.05,
) -> dict[str, Any]:
    """Pure retention decision (no model, no activation)."""
    new_gain = round(candidate_score - baseline_score, 4)
    previous_change = round(previous_capability_candidate - previous_capability_baseline, 4)
    retained_previous = previous_change >= -allowed_regression
    acquired_new = new_gain >= min_meaningful_delta
    decision = "retained" if retained_previous else "regression"
    if not acquired_new:
        decision = "not_established" if retained_previous else "regression"
    return {
        "new_capability_gain": new_gain,
        "previous_capability_change": previous_change,
        "retained_previous": retained_previous,
        "acquired_new_meaningful": acquired_new,
        "allowed_regression": allowed_regression,
        "min_meaningful_delta": min_meaningful_delta,
        "decision": decision,  # retained | not_established | regression
        "activated": False,
        "promoted": False,  # controlled promotion requires separate owner action
        "note": "descriptive on supplied scores; not proof; promotion gate unchanged",
    }


def demonstrate_central(
    workspace: str | Path,
    base_model: str | Path,
    *,
    session: TeachingSession,
    examination,  # ExaminationResult
    objective: str,
    baseline_score: float,
    candidate_score: float,
    previous_capability_baseline: float,
    previous_capability_candidate: float,
    allowed_regression: float = 0.0,
    min_meaningful_delta: float = 0.05,
    steps: int = 1,
    require_gpu: bool = False,
    owner_approved: bool = False,
    owner_id: str = "demo",
    trainer=None,
    trainer_kwargs: dict[str, Any] | None = None,
    base_model_identity: str = "Qwen/Qwen3-1.7B",
    capability_gap: str | None = None,
    teacher_assisted: bool = True,
    student_questions: list[str] | None = None,
) -> dict[str, Any]:
    """Run the §60 chain end-to-end. Nothing is activated or promoted."""
    chain = {
        "user_objective": objective,
        "development_vector_update": True,
        "capability_gap": capability_gap or objective,
        "teacher_assisted_solution": bool(teacher_assisted),
        "student_questions": list(
            student_questions
            if student_questions is not None
            else [q.get("text", q.get("question", "")) for q in session.student_questions]
        ),
        "verified_experience": bool(session.teacher_explanations),
        "approved_dataset": None,  # set from pipeline snapshot
        "real_training": None,  # set from pipeline result
        "candidate_generation": None,
        "independent_examination": None,
        "previous_capability_evaluation": {
            "baseline": previous_capability_baseline,
            "candidate": previous_capability_candidate,
        },
        "retention_decision": None,
        "controlled_promotion": "not_activated",
    }

    if not owner_approved:
        return {
            "status": "blocked",
            "blockers": ["owner_approval_required"],
            "chain": chain,
            "activated": False,
            "promoted": False,
            "protocol_version": PROTOCOL_VERSION,
        }

    # Pillar I: user objective -> Development Vector update (saved; no inference)
    ws = Path(workspace)
    vector = UserDevelopmentVector(
        owner_id=owner_id,
        workspace_id=workspace_id_for(ws),
        learning_priorities=[objective],
    )
    vector.training_permissions = {"allow_training": True, "require_explicit_consent": True}
    store = DevelopmentVectorStore(ws / ".synapse" / "development.sqlite3")
    try:
        store.save(vector)
    finally:
        store.close()

    # independent examination must have passed before training data is trusted
    if examination is None or not getattr(examination, "passed", False):
        return {
            "status": "blocked",
            "blockers": ["independent_examination_not_passed"],
            "chain": chain,
            "activated": False,
            "promoted": False,
            "protocol_version": PROTOCOL_VERSION,
        }

    pipeline_result = (
        TeachingTrainingPipeline(Path(workspace), trainer=trainer)
        .run(
            session,
            examination=examination,
            base_model=base_model,
            steps=steps,
            require_gpu=require_gpu,
            owner_approved=True,
            owner_id=owner_id,
            trainer_kwargs=trainer_kwargs or {},
        )
        .to_dict()
    )

    training_ok = pipeline_result.get("status") == "completed" and bool(
        pipeline_result.get("adapter_path")
    )
    chain["approved_dataset"] = pipeline_result.get("snapshot_id")
    chain["real_training"] = {
        "status": pipeline_result.get("status"),
        "promotion_status": pipeline_result.get("promotion_status"),
    }
    chain["candidate_generation"] = pipeline_result.get("adapter_path")
    chain["independent_examination"] = {
        "passed": bool(getattr(examination, "passed", False)),
        "examination_id": getattr(examination, "examination_id", ""),
    }
    chain["retention_decision"] = retention_decision(
        baseline_score=baseline_score,
        candidate_score=candidate_score,
        previous_capability_baseline=previous_capability_baseline,
        previous_capability_candidate=previous_capability_candidate,
        allowed_regression=allowed_regression,
        min_meaningful_delta=min_meaningful_delta,
    )
    chain["controlled_promotion"] = "not_activated"  # separate owner action; gate unchanged

    return {
        "status": "completed" if training_ok else "incomplete",
        "pipeline": pipeline_result,
        "chain": chain,
        "retention_decision": chain["retention_decision"],
        "activated": False,
        "promoted": False,
        "promotion_gate": pipeline_result.get(
            "promotion_gate", "holdout_loss_and_no_behavioral_regression"
        ),
        "base_model_identity": base_model_identity,
        "protocol_version": PROTOCOL_VERSION,
        "note": "vertical slice; not proof of central hypothesis; no activation",
    }
