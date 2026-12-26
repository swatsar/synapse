"""Independent examination of a teaching session (Pillar II / Pillar III).

The teacher that produced the training material is not allowed to be the sole
examiner. This module scores only evidence produced outside the dialogue:
independent verifier results and hidden holdout tasks executed without the
teacher. Teacher explanations, demonstrations and assisted practice are
recorded as provenance but never counted as proof of acquired competence.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

PROTOCOL_VERSION: str = "1.0"
DEFAULT_REQUIRED_SCORE: float = 0.70
DEFAULT_MAX_REGRESSION: float = 0.10
MIN_HOLDOUT_TASKS: int = 3


@dataclass(frozen=True)
class ExaminationResult:
    """Verdict of an independent, teacher-free examination."""

    examination_id: str
    session_id: str
    capability: str
    passed: bool
    model_only_score: float
    assisted_score: float
    teacher_dependency: float
    baseline: float | None
    holdout_count: int
    independent_evidence_count: int
    reasons: tuple[str, ...] = field(default_factory=tuple)
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExaminationResult":
        payload = dict(data)
        payload["reasons"] = tuple(payload.get("reasons") or ())
        return cls(**{k: v for k, v in payload.items() if k in cls.__dataclass_fields__})


def _score(results: list[dict[str, Any]]) -> float | None:
    values: list[float] = []
    for result in results:
        score = result.get("score")
        if score is None:
            passed = result.get("passed")
            if passed is True:
                score = 1.0
            elif passed is False:
                score = 0.0
        if isinstance(score, (int, float)):
            values.append(float(score))
    if not values:
        return None
    return sum(values) / len(values)


def independent_examine(
    session: Any,
    *,
    holdout_results: list[dict[str, Any]] | None = None,
    required_score: float = DEFAULT_REQUIRED_SCORE,
    max_regression: float = DEFAULT_MAX_REGRESSION,
    baseline: float | None = None,
    examination_id: str = "",
) -> ExaminationResult:
    """Evaluate a session using only independent, teacher-free evidence.

    ``holdout_results`` are results on unseen tasks. Each item may carry
    ``score`` or ``passed`` plus the assistance flags ``teacher_assisted`` and
    ``with_tools``. Assisted results are scored separately and may never raise
    the model-only score.
    """
    import uuid

    holdout = [r for r in (holdout_results or []) if isinstance(r, dict)]
    independent = [
        e for e in (getattr(session, "independent_evidence", None) or [])
        if isinstance(e, dict) and e.get("passed") is True
    ]

    model_only = [r for r in holdout if not r.get("teacher_assisted") and not r.get("with_tools")]
    assisted = holdout
    model_score = _score(model_only)
    assisted_score = _score(assisted) or 0.0
    effective_model_score = model_score if model_score is not None else 0.0

    reasons: list[str] = []
    if not independent:
        reasons.append("no independent verifier evidence passed")
    if len(holdout) < MIN_HOLDOUT_TASKS:
        reasons.append(f"fewer than {MIN_HOLDOUT_TASKS} unseen holdout tasks")
    if model_score is None:
        reasons.append("no teacher-free holdout score")
    elif effective_model_score < required_score:
        reasons.append("model-only holdout score below required threshold")
    if baseline is not None and effective_model_score < baseline - max_regression:
        reasons.append("model-only score regressed beyond the allowed margin")

    passed = not reasons
    return ExaminationResult(
        examination_id=examination_id or f"exam_{uuid.uuid4().hex}",
        session_id=str(getattr(session, "session_id", "")),
        capability=str(getattr(session, "target_capability", "")),
        passed=passed,
        model_only_score=round(effective_model_score, 6),
        assisted_score=round(assisted_score, 6),
        teacher_dependency=round(max(0.0, assisted_score - effective_model_score), 6),
        baseline=baseline,
        holdout_count=len(holdout),
        independent_evidence_count=len(independent),
        reasons=tuple(reasons),
    )


__all__ = [
    "DEFAULT_MAX_REGRESSION",
    "DEFAULT_REQUIRED_SCORE",
    "MIN_HOLDOUT_TASKS",
    "PROTOCOL_VERSION",
    "ExaminationResult",
    "independent_examine",
]
