"""Deterministic adaptive curriculum derived from the User Development Vector.

The curriculum engine does not generate artificial practice loops. It turns
real user goals, declared priorities and detected capability gaps into an
auditable plan with explicit evaluation and retention conditions. A learned
selector may shadow this baseline later, but only after it beats it on real
data.
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from synapse.development.models import CapabilityStatus, UserDevelopmentVector

PROTOCOL_VERSION: str = "1.0"
DEFAULT_REQUIRED_SCORE: float = 0.70
DEFAULT_MAX_REGRESSION: float = 0.10
DEFAULT_MIN_HOLDOUT_TASKS: int = 3


@dataclass(frozen=True)
class LearningObjective:
    objective_id: str
    statement: str
    target_capability: str
    priority: float
    source: str
    evidence: tuple[str, ...] = field(default_factory=tuple)
    prerequisites: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["evidence"] = list(self.evidence)
        data["prerequisites"] = list(self.prerequisites)
        return data


@dataclass(frozen=True)
class CurriculumPlan:
    plan_id: str
    owner_id: str
    workspace_id: str
    objective: LearningObjective
    initial_competence: float
    learning_materials: tuple[str, ...]
    practice_tasks: tuple[str, ...]
    evaluation_criteria: dict[str, Any]
    retention_requirements: dict[str, float]
    budget: dict[str, Any]
    completion_conditions: tuple[str, ...]
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["objective"] = self.objective.to_dict()
        data["learning_materials"] = list(self.learning_materials)
        data["practice_tasks"] = list(self.practice_tasks)
        data["completion_conditions"] = list(self.completion_conditions)
        return data


def _stable_id(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


class AdaptiveCurriculumEngine:
    """Select the next worthwhile objective from a development vector."""

    def candidates(self, vector: UserDevelopmentVector) -> list[LearningObjective]:
        candidates: list[LearningObjective] = []
        seen: set[str] = set()

        def add(statement: str, *, priority: float, source: str, evidence: str) -> None:
            text = statement.strip()
            if not text:
                return
            key = text.lower()
            if key in seen:
                return
            seen.add(key)
            candidates.append(LearningObjective(
                objective_id=f"obj_{_stable_id(source + '|' + key)}",
                statement=text,
                target_capability=text[:80],
                priority=max(0.0, min(1.0, priority)),
                source=source,
                evidence=(evidence,) if evidence else (),
            ))

        for goal in vector.goals:
            if goal.status.value != "active":
                continue
            add(goal.statement, priority=goal.priority, source=f"goal:{goal.goal_id}",
                evidence=f"user goal ({goal.kind.value}, {goal.horizon.value})")
        for index, priority_text in enumerate(vector.learning_priorities):
            add(priority_text, priority=max(0.1, 0.9 - index * 0.1),
                source=f"learning_priority:{index}", evidence="declared learning priority")
        for index, gap_text in enumerate(vector.capability_gaps):
            add(gap_text, priority=max(0.1, 0.8 - index * 0.05),
                source=f"capability_gap:{index}", evidence="detected capability gap")

        # Explicit user goals outrank declared priorities and detected gaps at
        # equal priority. Hash ordering alone made the choice depend on IDs.
        def rank(item: LearningObjective) -> int:
            if item.source.startswith("goal:"):
                return 0
            if item.source.startswith("learning_priority:"):
                return 1
            return 2

        candidates.sort(key=lambda item: (-item.priority, rank(item), item.objective_id))
        return candidates

    def build(
        self,
        vector: UserDevelopmentVector,
        *,
        owner_id: str = "",
        workspace_id: str = "",
        require_independent_exam: bool = True,
    ) -> CurriculumPlan | None:
        """Build the next curriculum, or ``None`` when no objective exists."""
        candidates = self.candidates(vector)
        if not candidates:
            return None
        objective = candidates[0]

        capability = next(
            (c for c in vector.capability_graph.nodes.values()
             if c.name == objective.target_capability),
            None,
        )
        initial = capability.measured_performance if capability else None
        initial_competence = float(initial) if isinstance(initial, (int, float)) else 0.0
        prerequisites = tuple(sorted(set(capability.prerequisites))) if capability else ()

        retention = {
            name: float(score)
            for name, score in vector.retention_requirements.items()
            if isinstance(score, (int, float))
        }
        retention.setdefault(objective.target_capability, 0.80)

        evaluation: dict[str, Any] = {
            "required_model_only_score": DEFAULT_REQUIRED_SCORE,
            "max_allowed_regression": DEFAULT_MAX_REGRESSION,
            "min_holdout_tasks": DEFAULT_MIN_HOLDOUT_TASKS,
            "require_independent_evidence": True,
            "require_independent_exam": require_independent_exam,
            "teacher_assisted_score_reported_separately": True,
        }
        budget = dict(vector.resource_preferences)
        budget.setdefault("max_consultation_turns", 5)
        budget.setdefault("allow_training", bool(vector.training_permissions.get("allow_training")))

        completion = (
            "independent examination passed on unseen tasks without the teacher",
            f"model-only score >= {DEFAULT_REQUIRED_SCORE}",
            "previously acquired capabilities remain within allowed regression margin",
            "training used only verified experience with confirmed usage rights",
        )
        return CurriculumPlan(
            plan_id=f"cur_{uuid.uuid4().hex}",
            owner_id=owner_id or vector.owner_id,
            workspace_id=workspace_id or vector.workspace_id,
            objective=objective,
            initial_competence=initial_competence,
            learning_materials=(
                "verified teacher explanations with provenance",
                "captured demonstrations and artefacts",
                "deterministic acceptance criteria from the user objective",
            ),
            practice_tasks=(
                "guided practice with independent validation",
                "teacher-free transfer task on an unseen example",
                "historical task replay for already acquired capabilities",
            ),
            evaluation_criteria=evaluation,
            retention_requirements=retention,
            budget=budget,
            completion_conditions=completion,
        )


__all__ = [
    "DEFAULT_MAX_REGRESSION",
    "DEFAULT_MIN_HOLDOUT_TASKS",
    "DEFAULT_REQUIRED_SCORE",
    "PROTOCOL_VERSION",
    "AdaptiveCurriculumEngine",
    "CurriculumPlan",
    "LearningObjective",
]
