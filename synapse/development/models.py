"""Data model for the User Development Vector (Pillar I)."""
from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any


def _now() -> str:
    return datetime.now(UTC).isoformat()


class GoalKind(str, Enum):
    EXPLICIT = "explicit"
    INFERRED = "inferred"


class GoalHorizon(str, Enum):
    SHORT = "short"
    LONG = "long"


class GoalStatus(str, Enum):
    ACTIVE = "active"
    DORMANT = "dormant"
    DEPRECATED = "deprecated"
    CANCELLED = "cancelled"


class CapabilityStatus(str, Enum):
    ACTIVE = "active"
    SECONDARY = "secondary"
    DORMANT = "dormant"
    REQUIRES_REFRESH = "requires_refresh"
    DEPRECATED = "deprecated"
    REGRESSION_DETECTED = "regression_detected"
    RETIRED_BY_USER = "retired_by_user"


@dataclass
class UserGoal:
    goal_id: str = field(default_factory=lambda: f"goal_{uuid.uuid4().hex}")
    statement: str = ""
    kind: GoalKind = GoalKind.EXPLICIT
    horizon: GoalHorizon = GoalHorizon.SHORT
    status: GoalStatus = GoalStatus.ACTIVE
    priority: float = 0.5
    evidence: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["kind"] = self.kind.value
        data["horizon"] = self.horizon.value
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UserGoal":
        payload = dict(data)
        payload["kind"] = GoalKind(payload.get("kind", GoalKind.EXPLICIT.value))
        payload["horizon"] = GoalHorizon(payload.get("horizon", GoalHorizon.SHORT.value))
        payload["status"] = GoalStatus(payload.get("status", GoalStatus.ACTIVE.value))
        return cls(**payload)


@dataclass
class Capability:
    capability_id: str = field(default_factory=lambda: f"cap_{uuid.uuid4().hex}")
    name: str = ""
    domain: str = ""
    status: CapabilityStatus = CapabilityStatus.ACTIVE
    prerequisites: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    measured_performance: float | None = None
    baseline_performance: float | None = None
    last_evaluation_at: str | None = None
    acquisition_history: list[dict[str, Any]] = field(default_factory=list)
    retention_history: list[dict[str, Any]] = field(default_factory=list)
    associated_models: list[str] = field(default_factory=list)
    associated_adapters: list[str] = field(default_factory=list)
    associated_skills: list[str] = field(default_factory=list)
    associated_agents: list[str] = field(default_factory=list)
    resource_requirements: dict[str, Any] = field(default_factory=dict)
    known_limitations: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Capability":
        payload = dict(data)
        payload["status"] = CapabilityStatus(payload.get("status", CapabilityStatus.ACTIVE.value))
        return cls(**payload)


@dataclass
class CapabilityGraph:
    nodes: dict[str, Capability] = field(default_factory=dict)

    def add(self, capability: Capability) -> Capability:
        self.nodes[capability.capability_id] = capability
        return capability

    def get(self, capability_id: str) -> Capability | None:
        return self.nodes.get(capability_id)

    def remove(self, capability_id: str) -> None:
        self.nodes.pop(capability_id, None)

    def by_status(self, status: CapabilityStatus) -> list[Capability]:
        return [c for c in self.nodes.values() if c.status == status]

    def to_dict(self) -> dict[str, Any]:
        return {"nodes": {k: v.to_dict() for k, v in self.nodes.items()}}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CapabilityGraph":
        graph = cls()
        for cap_id, payload in (data.get("nodes") or {}).items():
            graph.nodes[cap_id] = Capability.from_dict(payload)
        return graph


@dataclass
class UserDevelopmentVector:
    vector_id: str = field(default_factory=lambda: f"udv_{uuid.uuid4().hex}")
    owner_id: str = ""
    workspace_id: str = ""
    version: int = 1
    goals: list[UserGoal] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    interests: list[str] = field(default_factory=list)
    active_projects: list[str] = field(default_factory=list)
    recurring_tasks: list[str] = field(default_factory=list)
    preferred_workflows: list[str] = field(default_factory=list)
    capability_graph: CapabilityGraph = field(default_factory=CapabilityGraph)
    capability_gaps: list[str] = field(default_factory=list)
    learning_priorities: list[str] = field(default_factory=list)
    retention_requirements: dict[str, float] = field(default_factory=dict)
    resource_preferences: dict[str, Any] = field(default_factory=dict)
    user_feedback: list[dict[str, Any]] = field(default_factory=list)
    privacy_policy: dict[str, Any] = field(default_factory=lambda: {
        "allow_external_teachers": True,
        "allow_memory_sharing": False,
        "allow_training_on_user_data": False,
    })
    training_permissions: dict[str, Any] = field(default_factory=lambda: {
        "allow_training": False,
        "require_explicit_consent": True,
    })
    updated_at: str = field(default_factory=_now)
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vector_id": self.vector_id,
            "owner_id": self.owner_id,
            "workspace_id": self.workspace_id,
            "version": self.version,
            "goals": [g.to_dict() for g in self.goals],
            "domains": list(self.domains),
            "interests": list(self.interests),
            "active_projects": list(self.active_projects),
            "recurring_tasks": list(self.recurring_tasks),
            "preferred_workflows": list(self.preferred_workflows),
            "capability_graph": self.capability_graph.to_dict(),
            "capability_gaps": list(self.capability_gaps),
            "learning_priorities": list(self.learning_priorities),
            "retention_requirements": dict(self.retention_requirements),
            "resource_preferences": dict(self.resource_preferences),
            "user_feedback": list(self.user_feedback),
            "privacy_policy": dict(self.privacy_policy),
            "training_permissions": dict(self.training_permissions),
            "updated_at": self.updated_at,
            "created_at": self.created_at,
            "protocol_version": "1.0",
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UserDevelopmentVector":
        payload = dict(data)
        payload.pop("protocol_version", None)
        payload["goals"] = [UserGoal.from_dict(g) for g in (payload.get("goals") or [])]
        payload["capability_graph"] = CapabilityGraph.from_dict(payload.get("capability_graph") or {})
        return cls(**{k: v for k, v in payload.items() if k in cls.__dataclass_fields__})

    def add_goal(self, goal: UserGoal) -> UserGoal:
        self.goals.append(goal)
        self._touch()
        return goal

    def cancel_goal(self, goal_id: str) -> bool:
        for goal in self.goals:
            if goal.goal_id == goal_id:
                goal.status = GoalStatus.CANCELLED
                goal.updated_at = _now()
                self._touch()
                return True
        return False

    def _touch(self) -> None:
        self.version += 1
        self.updated_at = _now()