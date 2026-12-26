"""Typed records for the local agent task board (tasker).

The task board is a coordination ledger, not an execution engine. It records
who asked for work, which agent claimed it under a fencing lease, what evidence
was submitted, and who accepted or rejected it. Executing any work still goes
through the unified InvocationService and the normal orchestrator/runtime.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

PROTOCOL_VERSION = "1.0"


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class TaskBoardStatus(str, Enum):
    OPEN = "open"
    CLAIMED = "claimed"
    SUBMITTED = "submitted"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = frozenset({TaskBoardStatus.COMPLETED, TaskBoardStatus.CANCELLED})

ALLOWED_TRANSITIONS: dict[TaskBoardStatus, frozenset[TaskBoardStatus]] = {
    TaskBoardStatus.OPEN: frozenset({TaskBoardStatus.CLAIMED, TaskBoardStatus.CANCELLED}),
    TaskBoardStatus.CLAIMED: frozenset(
        {
            TaskBoardStatus.OPEN,
            TaskBoardStatus.SUBMITTED,
            TaskBoardStatus.CANCELLED,
        }
    ),
    TaskBoardStatus.SUBMITTED: frozenset(
        {
            TaskBoardStatus.COMPLETED,
            TaskBoardStatus.OPEN,
            TaskBoardStatus.CANCELLED,
        }
    ),
    TaskBoardStatus.COMPLETED: frozenset(),
    TaskBoardStatus.CANCELLED: frozenset(),
}


def can_transition(current: TaskBoardStatus, target: TaskBoardStatus) -> bool:
    return target in ALLOWED_TRANSITIONS.get(current, frozenset())


class TaskBoardError(ValueError):
    """Base error for invalid or conflicting task-board operations."""


class TaskBoardNotFound(TaskBoardError):
    """The task/message does not exist in the caller's scope."""


class TaskBoardConflict(TaskBoardError):
    """The requested operation conflicts with the task's current state."""


@dataclass(frozen=True)
class TaskScope:
    """Server-resolved isolation scope for every task-board operation."""

    tenant_id: str = "local"
    workspace_id: str = ""
    board_id: str = "default"


@dataclass(frozen=True)
class BoardTask:
    task_id: str
    tenant_id: str
    workspace_id: str
    board_id: str
    title: str
    description: str
    acceptance_criteria: tuple[str, ...] = ()
    required_capabilities: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    parent_task_id: str | None = None
    priority: int = 5
    source_kind: str = "operator"
    source_id: str = ""
    correlation_id: str | None = None
    external_ref: str | None = None
    created_by_kind: str = "principal"
    created_by_id: str = ""
    status: TaskBoardStatus = TaskBoardStatus.OPEN
    claimed_by: str | None = None
    lease_expires_at: str | None = None
    version: int = 1
    result_summary: str | None = None
    result_evidence: dict[str, Any] | None = None
    accepted_by: str | None = None
    accepted_at: str | None = None
    acceptance_note: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "board_id": self.board_id,
            "title": self.title,
            "description": self.description,
            "acceptance_criteria": list(self.acceptance_criteria),
            "required_capabilities": list(self.required_capabilities),
            "depends_on": list(self.depends_on),
            "parent_task_id": self.parent_task_id,
            "priority": self.priority,
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "correlation_id": self.correlation_id,
            "external_ref": self.external_ref,
            "created_by_kind": self.created_by_kind,
            "created_by_id": self.created_by_id,
            "status": self.status.value,
            "claimed_by": self.claimed_by,
            "lease_expires_at": self.lease_expires_at,
            "version": self.version,
            "result_summary": self.result_summary,
            "result_evidence": self.result_evidence,
            "accepted_by": self.accepted_by,
            "accepted_at": self.accepted_at,
            "acceptance_note": self.acceptance_note,
            "metadata": self.metadata,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "protocol_version": PROTOCOL_VERSION,
        }


@dataclass(frozen=True)
class TaskMessage:
    message_id: str
    task_id: str
    sender_kind: str
    sender_id: str
    message_type: str
    body: str
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "task_id": self.task_id,
            "sender_kind": self.sender_kind,
            "sender_id": self.sender_id,
            "message_type": self.message_type,
            "body": self.body,
            "metadata": self.metadata,
            "created_at": self.created_at,
            "protocol_version": PROTOCOL_VERSION,
        }


__all__ = [
    "ALLOWED_TRANSITIONS",
    "BoardTask",
    "PROTOCOL_VERSION",
    "TERMINAL_STATUSES",
    "TaskBoardConflict",
    "TaskBoardError",
    "TaskBoardNotFound",
    "TaskBoardStatus",
    "TaskMessage",
    "TaskScope",
    "can_transition",
    "now_iso",
]
