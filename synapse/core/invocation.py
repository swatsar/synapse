"""Typed contracts for the unified invocation pipeline.

Every action that can change state must be described by an :class:`ActionManifest`
and executed through :class:`~synapse.api.invocation_service.InvocationService`.

The split is deliberate:

* :class:`InvocationRequest` is what the caller asks for. It never carries a
  trusted risk level, capability grant or approval boolean.
* :class:`AuthorizationDecision` is what the server concluded before executing.
* :class:`InvocationResult` is what actually happened.

Nothing in the request is trusted merely because the client sent it: the
principal, capabilities, risk and approval fingerprint are resolved or verified
by the service.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

PROTOCOL_VERSION: str = "1.0"


class InvocationStatus(str, Enum):
    """Terminal or in-flight status of an invocation."""

    SUCCESS = "success"
    DENIED = "denied"
    APPROVAL_REQUIRED = "approval_required"
    UNSUPPORTED = "unsupported"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"
    CONFLICT = "conflict"
    TIMEOUT = "timeout"
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"
    NOT_FOUND = "not_found"
    UNVERIFIED = "unverified"


class CheckpointPolicy(str, Enum):
    """How a missing checkpoint affects the action.

    ``REQUIRED`` is only meaningful when the checkpoint records the artifacts
    that would actually need restoring. A control-plane state blob is not a
    substitute for a file pre-image.
    """

    NONE = "none"
    OPTIONAL = "optional"
    REQUIRED = "required"


def canonical_payload(
    action_type: str,
    action_name: str,
    params: Mapping[str, Any],
    *,
    credential_binding: str | None = None,
) -> str:
    """Serialize an action and its parameters deterministically."""
    payload: dict[str, Any] = {
        "action_type": action_type,
        "action_name": action_name,
        "params": dict(params),
    }
    if credential_binding:
        payload["credential_binding"] = credential_binding
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def action_fingerprint(
    action_type: str,
    action_name: str,
    params: Mapping[str, Any],
    *,
    credential_binding: str | None = None,
) -> str:
    """Fingerprint the exact action parameters approved by a human."""
    return hashlib.sha256(
        canonical_payload(
            action_type, action_name, params, credential_binding=credential_binding
        ).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class Principal:
    """Server-resolved execution identity.

    The runtime adapter resolves this from authenticated server state. A
    request body can never supply or widen it.
    """

    principal_id: str
    capabilities: tuple[str, ...] = ()
    workspace_root: Path = field(default_factory=lambda: Path.cwd())
    role: str = "operator"
    tenant_id: str = "local"
    session_id: str | None = None
    authenticated: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "capabilities", tuple(self.capabilities))
        object.__setattr__(
            self, "workspace_root", Path(self.workspace_root).expanduser().resolve()
        )


@dataclass(frozen=True)
class ApprovalReference:
    """Reference to a persisted, parameter-bound approval."""

    approval_id: str
    fingerprint: str


@dataclass(frozen=True)
class InvocationRequest:
    """Immutable request for one governed action."""

    principal: Principal
    action_type: str
    action_name: str
    params: Mapping[str, Any] = field(default_factory=dict)
    invocation_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    workspace_id: str | None = None
    session_id: str | None = None
    task_id: str | None = None
    run_id: str | None = None
    resource_scope: tuple[str, ...] = ()
    idempotency_key: str | None = None
    deadline: datetime | None = None
    trace_id: str | None = None
    approval: ApprovalReference | None = None
    # Server-built restore-point description. Never accepted from a client;
    # it is excluded from the approval fingerprint because the fingerprint
    # covers the exact action parameters, not incidental recovery data.
    checkpoint_state: Mapping[str, Any] = field(default_factory=dict)
    # Opaque, one-time reference to a raw secret held outside the ledger.
    # Deliberately excluded from the fingerprint and from all persisted params.
    secret_handoff: str | None = None
    # HMAC of the staged secret; included in the fingerprint so an approval
    # cannot be reused after the credential changes.
    credential_binding: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", MappingProxyType(copy.deepcopy(dict(self.params))))
        object.__setattr__(
            self,
            "checkpoint_state",
            MappingProxyType(copy.deepcopy(dict(self.checkpoint_state))),
        )
        object.__setattr__(self, "resource_scope", tuple(self.resource_scope))
        if isinstance(self.deadline, datetime) and self.deadline.tzinfo is None:
            object.__setattr__(self, "deadline", self.deadline.replace(tzinfo=UTC))

    @property
    def action_key(self) -> str:
        return f"{self.action_type}/{self.action_name}"

    @property
    def fingerprint(self) -> str:
        return action_fingerprint(
            self.action_type,
            self.action_name,
            self.params,
            credential_binding=self.credential_binding,
        )


@dataclass(frozen=True)
class ActionManifest:
    """Server-owned description of an executable action.

    Registration is the allow-list: an action without a manifest is
    ``unsupported`` and cannot be executed.
    """

    action_type: str
    action_name: str
    required_capabilities: tuple[str, ...] = ()
    risk_level: int = 1
    requires_approval: bool | None = None
    checkpoint_policy: CheckpointPolicy = CheckpointPolicy.NONE
    idempotency_required: bool = False
    resource_scope: str = "none"  # "workspace" enforces every scope path
    description: str = ""
    allow_unauthenticated: bool = False
    version: str = "1.0"  # bound into action approvals

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "required_capabilities", tuple(self.required_capabilities)
        )
        if not 1 <= int(self.risk_level) <= 5:
            raise ValueError("risk_level must be between 1 and 5")
        if self.resource_scope not in {"none", "workspace"}:
            raise ValueError("resource_scope must be 'none' or 'workspace'")

    @property
    def action_key(self) -> str:
        return f"{self.action_type}/{self.action_name}"

    @property
    def approval_required(self) -> bool:
        if self.requires_approval is not None:
            return bool(self.requires_approval)
        from synapse.config.settings import approval_risk_threshold

        return int(self.risk_level) >= approval_risk_threshold()


@dataclass(frozen=True)
class AuthorizationDecision:
    """Result of every mandatory check performed before execution."""

    invocation_id: str
    action_key: str
    allowed: bool
    status: InvocationStatus
    reason: str = ""
    effective_risk: int = 1
    required_capabilities: tuple[str, ...] = ()
    approval_required: bool = False
    approval_validated: bool = False
    approval_id: str | None = None
    checkpoint_policy: CheckpointPolicy = CheckpointPolicy.NONE
    fingerprint: str = ""
    principal_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "invocation_id": self.invocation_id,
            "action_key": self.action_key,
            "allowed": self.allowed,
            "status": self.status.value,
            "reason": self.reason,
            "effective_risk": self.effective_risk,
            "required_capabilities": list(self.required_capabilities),
            "approval_required": self.approval_required,
            "approval_validated": self.approval_validated,
            "approval_id": self.approval_id,
            "checkpoint_policy": self.checkpoint_policy.value,
            "fingerprint": self.fingerprint,
            "principal_id": self.principal_id,
            "protocol_version": PROTOCOL_VERSION,
        }


@dataclass
class InvocationResult:
    """Actual outcome of an invocation.

    ``success`` is never derived from a caller-supplied flag: it is only true
    when the executor ran and reported a success-shaped result.
    """

    invocation_id: str
    status: InvocationStatus
    success: bool
    action_type: str
    action_name: str
    run_id: str | None = None
    task_id: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    requires_approval: bool = False
    checkpoint_id: str | None = None
    duplicate: bool = False
    decision: AuthorizationDecision | None = None
    receipt: dict[str, Any] = field(default_factory=dict)
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "invocation_id": self.invocation_id,
            "status": self.status.value,
            "success": self.success,
            "action_type": self.action_type,
            "action_name": self.action_name,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "result": self.result,
            "error": self.error,
            "requires_approval": self.requires_approval,
            "checkpoint_id": self.checkpoint_id,
            "duplicate": self.duplicate,
            "decision": self.decision.to_dict() if self.decision else None,
            "receipt": self.receipt,
            "protocol_version": self.protocol_version,
        }


@dataclass(frozen=True)
class ExecutionReceipt:
    """Evidence about one attempt, available after the ledger claim.

    It never asserts that an external side effect happened. External operation
    ids are included only when the executor actually reports one.
    """

    invocation_id: str
    action_key: str
    executor_identity: str | None
    external_operation_id: str | None
    request_fingerprint: str
    executed_at: str | None
    local_status: str


@dataclass(frozen=True)
class ExecutionObservation:
    """What an observer could actually verify about the external world."""

    invocation_id: str
    observed_external_state: Mapping[str, Any] = field(default_factory=dict)
    evidence: Mapping[str, Any] = field(default_factory=dict)
    observed_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    verification_status: str = "unverifiable"  # verified | contradicted | unverifiable
    confidence: float = 0.0

    def __post_init__(self) -> None:
        if self.verification_status not in {"verified", "contradicted", "unverifiable"}:
            raise ValueError("invalid verification_status")
        if not 0.0 <= float(self.confidence) <= 1.0:
            raise ValueError("confidence must be between 0 and 1")
        object.__setattr__(self, "confidence", float(self.confidence))
        object.__setattr__(self, "observed_external_state", MappingProxyType(copy.deepcopy(dict(self.observed_external_state))))
        object.__setattr__(self, "evidence", MappingProxyType(copy.deepcopy(dict(self.evidence))))


@dataclass(frozen=True)
class ReconciliationDecision:
    """Final, auditable conclusion for an indeterminate invocation."""

    invocation_id: str
    decision: str  # confirmed_success | confirmed_failure | needs_manual
    reason: str
    verification_status: str
    confidence: float
    manual_review_required: bool
    decided_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def __post_init__(self) -> None:
        if self.decision not in {"confirmed_success", "confirmed_failure", "needs_manual"}:
            raise ValueError("invalid reconciliation decision")


class InvocationError(Exception):
    """Raised only for programmer errors in the invocation wiring."""


FAILURE_STATUSES = {
    "failed",
    "blocked",
    "timeout",
    "cancelled",
    "canceled",
    "interrupted",
    "approval_required",
    "queued",
    "pending",
    "running",
    "unavailable",
    "unsupported",
}
