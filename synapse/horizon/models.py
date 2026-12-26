"""Typed records for durable long-horizon coding/computer task sessions."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

PROTOCOL_VERSION = "1.0"
HorizonScope = Any  # CognitionScope (kept as alias to avoid a new scope type)


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class HorizonError(ValueError):
    """Base error for invalid or conflicting horizon operations."""


class HorizonNotFound(HorizonError):
    """The horizon session/step does not exist in the caller's scope."""


class HorizonConflict(HorizonError):
    """The operation conflicts with current session/step state."""


class SessionStatus(str, Enum):
    ACTIVE = "active"
    PAUSED = "paused"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


TERMINAL_SESSION_STATUSES = frozenset({SessionStatus.COMPLETED, SessionStatus.CANCELLED})


class StepStatus(str, Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


FINAL_STEP_STATUSES = frozenset(
    {StepStatus.COMPLETED, StepStatus.FAILED, StepStatus.BLOCKED, StepStatus.SKIPPED}
)


@dataclass(frozen=True)
class HorizonStep:
    session_id: str
    step_id: str
    position: int
    title: str
    action_type: str
    action_name: str
    params: dict[str, Any] = field(default_factory=dict)
    required_capabilities: tuple[str, ...] = ()
    risk_level: int = 1
    requires_approval: bool = False
    status: StepStatus = StepStatus.PENDING
    attempts: int = 0
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: str = ""
    started_at: str | None = None
    completed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "step_id": self.step_id,
            "position": self.position,
            "title": self.title,
            "action_type": self.action_type,
            "action_name": self.action_name,
            "params": dict(self.params),
            "required_capabilities": list(self.required_capabilities),
            "risk_level": self.risk_level,
            "requires_approval": self.requires_approval,
            "status": self.status.value,
            "attempts": self.attempts,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "protocol_version": PROTOCOL_VERSION,
        }


@dataclass(frozen=True)
class HorizonSession:
    session_id: str
    tenant_id: str
    workspace_id: str
    user_id: str
    title: str
    objective: str
    acceptance_criteria: tuple[str, ...] = ()
    status: SessionStatus = SessionStatus.ACTIVE
    max_steps: int = 32
    max_attempts: int = 3
    steps_used: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    version: int = 1
    created_by_kind: str = "operator"
    created_by_id: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "user_id": self.user_id,
            "title": self.title,
            "objective": self.objective,
            "acceptance_criteria": list(self.acceptance_criteria),
            "status": self.status.value,
            "max_steps": self.max_steps,
            "max_attempts": self.max_attempts,
            "steps_used": self.steps_used,
            "metadata": dict(self.metadata),
            "version": self.version,
            "created_by_kind": self.created_by_kind,
            "created_by_id": self.created_by_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "protocol_version": PROTOCOL_VERSION,
        }


__all__ = [
    "FINAL_STEP_STATUSES",
    "HorizonConflict",
    "HorizonError",
    "HorizonNotFound",
    "HorizonScope",
    "HorizonSession",
    "HorizonStep",
    "PROTOCOL_VERSION",
    "SessionStatus",
    "StepStatus",
    "TERMINAL_SESSION_STATUSES",
    "now_iso",
]
