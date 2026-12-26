"""Typed models for the experimental Adaptive Cognitive Architecture kernel.

This is the stage-0 cognitive substrate described in the architecture note:
durable six-kind memory, long-horizon project state and provenance. It is a
coordination and knowledge layer only. It never executes tools, activates a
model, changes weights or grants capabilities; every mutation exposed over
HTTP goes through the InvocationService allow-list.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

PROTOCOL_VERSION = "1.0"


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class CognitionError(ValueError):
    """Base error for invalid or conflicting cognition operations."""


class CognitionNotFound(CognitionError):
    """The requested record does not exist inside the caller's scope."""


class CognitionConflict(CognitionError):
    """The requested operation conflicts with current state/version."""


class CognitionValidationError(CognitionError):
    """A supplied field failed validation."""


class MemoryKind(str, Enum):
    """The six memory types from the Adaptive Cognitive Architecture note."""

    WORKING = "working"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"
    PROSPECTIVE = "prospective"
    PROJECT = "project"


MEMORY_KINDS: tuple[str, ...] = tuple(kind.value for kind in MemoryKind)
MEMORY_SOURCE_KINDS = frozenset(
    {
        "operator",
        "agent",
        "external",
        "taskboard",
        "system",
        "consolidation",
        "training",
        "verification",
    }
)
MEMORY_VERIFICATIONS = frozenset({"unverified", "verified", "rejected"})


@dataclass(frozen=True)
class CognitionScope:
    """Isolation scope for cognitive memory and project state."""

    tenant_id: str = "local"
    workspace_id: str = ""
    user_id: str = "local"

    def key(self) -> str:
        return f"{self.tenant_id}/{self.workspace_id}/{self.user_id}"

    def to_dict(self) -> dict[str, str]:
        return {
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "user_id": self.user_id,
        }


@dataclass(frozen=True)
class CognitiveMemoryRecord:
    memory_id: str
    tenant_id: str
    workspace_id: str
    user_id: str
    kind: MemoryKind
    content: str
    summary: str = ""
    provenance: str = ""
    source_kind: str = "operator"
    source_id: str = ""
    tags: tuple[str, ...] = ()
    confidence: float = 0.5
    verification: str = "unverified"
    dedupe_key: str | None = None
    subject: str | None = None
    predicate: str | None = None
    object_value: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    expires_at: str | None = None
    expired_at: str | None = None
    supersedes: str | None = None
    superseded_by: str | None = None
    consolidated_from: tuple[str, ...] = ()
    content_hash: str = ""
    revision: int = 1
    created_at: str = ""
    updated_at: str = ""
    deleted_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "user_id": self.user_id,
            "kind": self.kind.value,
            "content": self.content,
            "summary": self.summary,
            "provenance": self.provenance,
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "tags": list(self.tags),
            "confidence": self.confidence,
            "verification": self.verification,
            "dedupe_key": self.dedupe_key,
            "subject": self.subject,
            "predicate": self.predicate,
            "object_value": self.object_value,
            "metadata": dict(self.metadata),
            "expires_at": self.expires_at,
            "expired_at": self.expired_at,
            "supersedes": self.supersedes,
            "superseded_by": self.superseded_by,
            "consolidated_from": list(self.consolidated_from),
            "content_hash": self.content_hash,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "deleted_at": self.deleted_at,
            "active": self.active,
            "protocol_version": PROTOCOL_VERSION,
        }

    @property
    def active(self) -> bool:
        return self.deleted_at is None and self.superseded_by is None and self.expired_at is None


class ProjectStatus(str, Enum):
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


PROJECT_TERMINAL_STATUSES = frozenset({ProjectStatus.COMPLETED, ProjectStatus.CANCELLED})
ALLOWED_PROJECT_TRANSITIONS: dict[ProjectStatus, frozenset[ProjectStatus]] = {
    ProjectStatus.ACTIVE: frozenset(
        {ProjectStatus.PAUSED, ProjectStatus.COMPLETED, ProjectStatus.CANCELLED}
    ),
    ProjectStatus.PAUSED: frozenset(
        {ProjectStatus.ACTIVE, ProjectStatus.COMPLETED, ProjectStatus.CANCELLED}
    ),
    ProjectStatus.COMPLETED: frozenset(),
    ProjectStatus.CANCELLED: frozenset(),
}


def can_transition_project(current: ProjectStatus, target: ProjectStatus) -> bool:
    return target in ALLOWED_PROJECT_TRANSITIONS.get(current, frozenset())


class PhaseStatus(str, Enum):
    PENDING = "pending"
    ACTIVE = "active"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


PHASE_STATUSES = frozenset(status.value for status in PhaseStatus)


@dataclass(frozen=True)
class ProjectPhase:
    phase_id: str
    name: str
    position: int
    status: PhaseStatus = PhaseStatus.PENDING
    progress: float = 0.0
    weight: float = 1.0
    task_ids: tuple[str, ...] = ()
    acceptance: tuple[str, ...] = ()
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase_id": self.phase_id,
            "name": self.name,
            "position": self.position,
            "status": self.status.value,
            "progress": self.progress,
            "weight": self.weight,
            "task_ids": list(self.task_ids),
            "acceptance": list(self.acceptance),
            "note": self.note,
        }


@dataclass(frozen=True)
class CognitiveProject:
    project_id: str
    tenant_id: str
    workspace_id: str
    user_id: str
    title: str
    objective: str
    status: ProjectStatus = ProjectStatus.ACTIVE
    board_id: str = "default"
    external_ref: str | None = None
    phases: tuple[ProjectPhase, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    version: int = 1
    created_by_kind: str = "operator"
    created_by_id: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "user_id": self.user_id,
            "title": self.title,
            "objective": self.objective,
            "status": self.status.value,
            "board_id": self.board_id,
            "external_ref": self.external_ref,
            "phases": [phase.to_dict() for phase in self.phases],
            "phase_count": len(self.phases),
            "metadata": dict(self.metadata),
            "version": self.version,
            "created_by_kind": self.created_by_kind,
            "created_by_id": self.created_by_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "protocol_version": PROTOCOL_VERSION,
        }


__all__ = [
    "ALLOWED_PROJECT_TRANSITIONS",
    "CognitionConflict",
    "CognitionError",
    "CognitionNotFound",
    "CognitionScope",
    "CognitionValidationError",
    "CognitiveMemoryRecord",
    "CognitiveProject",
    "MEMORY_KINDS",
    "MEMORY_SOURCE_KINDS",
    "MEMORY_VERIFICATIONS",
    "MemoryKind",
    "PHASE_STATUSES",
    "PROJECT_TERMINAL_STATUSES",
    "PROTOCOL_VERSION",
    "PhaseStatus",
    "ProjectPhase",
    "ProjectStatus",
    "can_transition_project",
    "now_iso",
]
