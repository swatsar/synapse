"""Unified invocation pipeline for every side-effecting action.

This module is the single gate between a caller and an executor. It is *not* a
new execution engine: handlers remain the existing orchestrator, skill library,
browser controller, patch applicator and slash engine. What changes is that an
action cannot reach any of them unless the server has:

1. validated the immutable request,
2. resolved a trusted principal,
3. found a registered action manifest (the allow-list),
4. enforced the workspace scope and capabilities,
5. verified a parameter-bound approval when the manifest requires one,
6. claimed an idempotency key when the action needs one,
7. satisfied the checkpoint policy,
8. executed the handler,
9. verified that the reported result is not a disguised failure,
10. persisted the outcome and audit events.

Any failed mandatory step blocks execution. There is deliberately no fallback
that calls an executor directly when this service is unavailable.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Optional

from synapse.core.invocation import (
    FAILURE_STATUSES,
    ActionManifest,
    ApprovalReference,
    AuthorizationDecision,
    CheckpointPolicy,
    ExecutionObservation,
    ExecutionReceipt,
    InvocationError,
    InvocationRequest,
    InvocationResult,
    InvocationStatus,
    Principal,
    ReconciliationDecision,
)
from synapse.core.invocation_store import ClaimResult, SqliteInvocationStore
from synapse.observability.logger import audit
from synapse.security.approval_authority import ApprovalAuthority

PROTOCOL_VERSION: str = "1.0"
logger = logging.getLogger("synapse.api.invocation_service")

Handler = Callable[[InvocationRequest], Any | Awaitable[Any]]


class _Delegation:
    """Minimal capability context handed to the existing capability manager."""

    def __init__(self, capabilities: tuple[str, ...]):
        self.capabilities = list(capabilities)


def _capability_allows(grant: str, required: str) -> bool:
    """Match one granted capability against a required capability.

    ``*`` is the only broad grant. Everything else must match exactly or use
    an explicit glob (for example ``fs:*``). There is no implicit prefix
    match that could turn ``fs:read`` into ``fs:write``.
    """
    if grant == "*":
        return True
    if grant == required:
        return True
    if any(char in grant for char in "*?["):
        return fnmatchcase(required, grant)
    return False


def _is_inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root)
        return True
    except (OSError, ValueError):
        return False


class InvocationService:
    """Authoritative authorization and execution gate."""

    def __init__(
        self,
        capability_manager: Any = None,
        *,
        workspace_root: str | Path | None = None,
        store: SqliteInvocationStore | None = None,
        approvals: ApprovalAuthority | None = None,
        checkpoint_manager: Any = None,
        lease_seconds: float = 60.0,
    ):
        self.capability_manager = capability_manager
        self.workspace_root = Path(
            workspace_root
            or getattr(capability_manager, "workspace_root", None)
            or Path.cwd()
        ).expanduser().resolve()
        self.store = store
        self.approvals = approvals
        self.checkpoint_manager = checkpoint_manager
        self.lease_seconds = max(0.05, float(lease_seconds))
        self.heartbeat_interval = max(0.05, self.lease_seconds / 3.0)
        self._manifests: dict[str, ActionManifest] = {}
        self._handlers: dict[str, Handler] = {}
        self._observers: dict[str, Callable[[ExecutionReceipt], Any]] = {}
        self._active: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Registry
    # ------------------------------------------------------------------
    def register(self, manifest: ActionManifest, handler: Handler) -> None:
        """Register the only executable form of an action."""
        key = manifest.action_key
        if key in self._manifests:
            raise InvocationError(f"Action already registered: {key}")
        self._manifests[key] = manifest
        self._handlers[key] = handler

    def manifest(self, action_type: str, action_name: str) -> ActionManifest | None:
        return self._manifests.get(f"{action_type}/{action_name}")

    def registered_actions(self) -> tuple[str, ...]:
        return tuple(sorted(self._manifests))

    def register_observer(
        self, action_key: str, observer: Callable[[ExecutionReceipt], Any]
    ) -> None:
        """Register a read-only state observer for an indeterminate action.

        An observer must never re-execute the side effect. Actions without an
        observer stay ``interrupted`` and require manual reconciliation.
        """
        self._observers[action_key] = observer

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------
    async def invoke(
        self,
        request: InvocationRequest,
        *,
        handler: Handler | None = None,
    ) -> InvocationResult:
        """Authorize and (only then) execute one action."""
        started_wall = datetime.now(UTC)
        started = time.monotonic()
        manifest = self.manifest(request.action_type, request.action_name)
        fingerprint = request.fingerprint

        def base_result(
            status: InvocationStatus,
            *,
            success: bool = False,
            result: dict[str, Any] | None = None,
            error: str | None = None,
            requires_approval: bool = False,
            checkpoint_id: str | None = None,
            duplicate: bool = False,
            decision: AuthorizationDecision | None = None,
        ) -> InvocationResult:
            receipt = {
                "invocation_id": request.invocation_id,
                "action_type": request.action_type,
                "action_name": request.action_name,
                "identity": request.principal.principal_id,
                "principal_id": request.principal.principal_id,
                "tenant_id": request.principal.tenant_id,
                "workspace_id": request.workspace_id
                or str(request.principal.workspace_root),
                "run_id": request.run_id,
                "task_id": request.task_id,
                "trace_id": request.trace_id,
                "idempotency_key": request.idempotency_key,
                "status": status.value,
                "success": success,
                "duplicate": duplicate,
                "started_at": started_wall.isoformat(),
                "completed_at": datetime.now(UTC).isoformat(),
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
                "protocol_version": PROTOCOL_VERSION,
            }
            if decision is not None:
                receipt.update(
                    {
                        "effective_risk": decision.effective_risk,
                        "required_capabilities": list(decision.required_capabilities),
                        "approval_required": decision.approval_required,
                        "approval_id": decision.approval_id,
                        "checkpoint_policy": decision.checkpoint_policy.value,
                        "fingerprint": decision.fingerprint,
                    }
                )
            if checkpoint_id:
                receipt["checkpoint_id"] = checkpoint_id
            return InvocationResult(
                invocation_id=request.invocation_id,
                status=status,
                success=success,
                action_type=request.action_type,
                action_name=request.action_name,
                run_id=request.run_id,
                task_id=request.task_id,
                result=result,
                error=error,
                requires_approval=requires_approval,
                checkpoint_id=checkpoint_id,
                duplicate=duplicate,
                decision=decision,
                receipt=receipt,
            )

        # 1. Validate request -------------------------------------------------
        def deny(
            status: InvocationStatus,
            reason: str,
            *,
            decision: AuthorizationDecision | None = None,
            result: dict[str, Any] | None = None,
            requires_approval: bool = False,
            event: str = "invocation_denied",
        ) -> InvocationResult:
            outcome = base_result(
                status,
                result=result,
                error=reason,
                requires_approval=requires_approval,
                decision=decision,
            )
            self._record_event(
                request.invocation_id,
                event,
                {
                    "action_key": request.action_key,
                    "status": status.value,
                    "reason": reason,
                    "principal_id": request.principal.principal_id,
                    "fingerprint": fingerprint,
                },
            )
            audit(
                {
                    "event": event,
                    "action_key": request.action_key,
                    "principal_id": request.principal.principal_id,
                    "status": status.value,
                    "reason": reason,
                    "protocol_version": PROTOCOL_VERSION,
                }
            )
            return outcome

        if not request.action_type or not request.action_name:
            return deny(InvocationStatus.DENIED, "action type and name are required")
        if request.principal is None or not isinstance(request.principal, Principal):
            return deny(InvocationStatus.DENIED, "a server-resolved principal is required")
        if not request.principal.authenticated and not (
            manifest and manifest.allow_unauthenticated
        ):
            return deny(InvocationStatus.DENIED, "caller is not authenticated")

        # 2. Resolve manifest and handler ------------------------------------
        if manifest is None:
            return deny(
                InvocationStatus.UNSUPPORTED,
                f"No action manifest is registered for {request.action_key}",
                event="invocation_unsupported",
            )
        selected_handler = handler or self._handlers.get(manifest.action_key)
        if selected_handler is None:
            return deny(
                InvocationStatus.UNAVAILABLE,
                f"No executor is configured for {manifest.action_key}",
                event="invocation_unavailable",
            )

        effective_risk = int(manifest.risk_level)
        approval_required = manifest.approval_required
        decision = AuthorizationDecision(
            invocation_id=request.invocation_id,
            action_key=manifest.action_key,
            allowed=False,
            status=InvocationStatus.DENIED,
            effective_risk=effective_risk,
            required_capabilities=manifest.required_capabilities,
            approval_required=approval_required,
            checkpoint_policy=manifest.checkpoint_policy,
            fingerprint=fingerprint,
            principal_id=request.principal.principal_id,
        )

        # 3. Workspace scope --------------------------------------------------
        if manifest.resource_scope == "workspace":
            for raw in request.resource_scope:
                candidate = Path(raw).expanduser()
                if not candidate.is_absolute():
                    candidate = self.workspace_root / candidate
                if not _is_inside(self.workspace_root, candidate):
                    return deny(
                        InvocationStatus.DENIED,
                        f"Resource is outside the workspace: {raw}",
                        decision=decision,
                    )

        # 4. Capability policy ------------------------------------------------
        missing: list[str] = []
        for required in manifest.required_capabilities:
            if not any(
                _capability_allows(grant, required)
                for grant in request.principal.capabilities
            ):
                missing.append(required)
        if missing:
            return deny(
                InvocationStatus.DENIED,
                f"Missing capabilities: {sorted(missing)}",
                decision=decision,
            )
        capability_error = await self._manager_denial(request.principal, manifest)
        if capability_error:
            return deny(InvocationStatus.DENIED, capability_error, decision=decision)

        # 4b. Idempotent replay is resolved before approval validation: a
        # completed action must replay even though its one-time approval has
        # already been consumed. A racing first execution is still serialized
        # by the atomic claim below.
        if request.idempotency_key and self.store is not None:
            existing = self.store.find_by_key(
                self._ledger_key(request.principal), request.idempotency_key
            )
            if existing is not None:
                if (
                    existing.action_key != manifest.action_key
                    or existing.fingerprint != fingerprint
                ):
                    return deny(
                        InvocationStatus.CONFLICT,
                        "Idempotency key was reused for different action parameters",
                        decision=decision,
                        event="invocation_conflict",
                    )
                if existing.status == "running":
                    return deny(
                        InvocationStatus.CONFLICT,
                        "An identical invocation is already running for this idempotency key",
                        decision=decision,
                        event="invocation_conflict",
                    )
                replay = self._from_claim(
                    ClaimResult("replay", existing),
                    request,
                    base_result,
                    deny,
                    decision,
                )
                if replay is not None:
                    return replay

        # 5. Approval ---------------------------------------------------------
        if approval_required:
            if self.approvals is None:
                return deny(
                    InvocationStatus.UNAVAILABLE,
                    "This action requires approval but no approval store is configured",
                    decision=decision,
                    event="invocation_unavailable",
                )
            reference = request.approval
            if reference is None:
                from synapse.security.approval_authority import redact_sensitive

                details = redact_sensitive(
                    {
                        "action": manifest.action_key,
                        "params": dict(request.params),
                        "resource_scope": list(request.resource_scope),
                        "task_id": request.task_id,
                        "run_id": request.run_id,
                        "workspace_id": str(request.principal.workspace_root),
                        "tenant_id": request.principal.tenant_id,
                    }
                )
                details["summary"] = {
                    "action": manifest.action_key,
                    "risk_level": effective_risk,
                    "required_capabilities": list(manifest.required_capabilities),
                    "fingerprint": fingerprint,
                    "manifest_version": manifest.version,
                    **(
                        {"credential_binding": request.credential_binding}
                        if request.credential_binding
                        else {}
                    ),
                }
                pending = self.approvals.request(
                    action_key=manifest.action_key,
                    fingerprint=fingerprint,
                    risk_level=effective_risk,
                    details=details,
                    requested_by=request.principal.principal_id,
                    principal_id=request.principal.principal_id,
                    tenant_id=request.principal.tenant_id,
                    workspace_id=str(request.principal.workspace_root),
                    manifest_version=manifest.version,
                    required_capabilities=manifest.required_capabilities,
                    credential_binding=request.credential_binding,
                )
                decision = AuthorizationDecision(
                    **{**decision.__dict__, "status": InvocationStatus.APPROVAL_REQUIRED}
                )
                return deny(
                    InvocationStatus.APPROVAL_REQUIRED,
                    "This action requires explicit human approval for its exact parameters",
                    decision=decision,
                    result={
                        "approval_required": True,
                        "approval_id": pending["id"],
                        "fingerprint": fingerprint,
                        "action_key": manifest.action_key,
                        "risk_level": effective_risk,
                    },
                    requires_approval=True,
                    event="invocation_approval_requested",
                )
            if not reference.approval_id:
                return deny(
                    InvocationStatus.DENIED,
                    "approval reference is missing an approval id",
                    decision=decision,
                )
            if reference.fingerprint and reference.fingerprint != fingerprint:
                return deny(
                    InvocationStatus.DENIED,
                    "approval reference does not match the exact action parameters",
                    decision=decision,
                )
            validation = self.approvals.validate(
                reference.approval_id,
                fingerprint,
                workspace_id=str(request.principal.workspace_root),
                tenant_id=request.principal.tenant_id,
                principal_id=request.principal.principal_id,
                manifest_version=manifest.version,
                credential_binding=request.credential_binding,
            )
            if not validation.ok:
                return deny(
                    InvocationStatus.DENIED,
                    f"Approval rejected: {validation.reason}",
                    decision=decision,
                )
            self._record_event(
                request.invocation_id,
                "approval_validated",
                {
                    "approval_id": reference.approval_id,
                    "action_key": manifest.action_key,
                    "principal_id": request.principal.principal_id,
                    "manifest_version": manifest.version,
                },
            )
            decision = AuthorizationDecision(
                **{
                    **decision.__dict__,
                    "approval_validated": True,
                    "approval_id": reference.approval_id,
                }
            )

        # 6. Deadline before claiming anything -------------------------------
        remaining = self._remaining_seconds(request.deadline)
        if remaining is not None and remaining <= 0:
            return deny(
                InvocationStatus.TIMEOUT,
                "Execution deadline has already passed",
                decision=decision,
                event="invocation_timeout",
            )

        # 7. Idempotency claim ------------------------------------------------
        if manifest.idempotency_required and not request.idempotency_key:
            return deny(
                InvocationStatus.CONFLICT,
                "This action requires an idempotency key",
                decision=decision,
                event="invocation_conflict",
            )
        if request.idempotency_key:
            if self.store is None and manifest.idempotency_required:
                return deny(
                    InvocationStatus.UNAVAILABLE,
                    "This action requires idempotency but no durable store is configured",
                    decision=decision,
                    event="invocation_unavailable",
                )
        claimed_owner: str | None = None
        if self.store is not None:
            claim = self.store.claim(
                invocation_id=request.invocation_id,
                principal_id=self._ledger_key(request.principal),
                idempotency_key=request.idempotency_key,
                action_key=manifest.action_key,
                fingerprint=fingerprint,
                task_id=request.task_id,
                run_id=request.run_id,
                lease_seconds=self.lease_seconds,
            )
            claimed = self._from_claim(claim, request, base_result, deny, decision)
            if claimed is not None:
                return claimed
            if claim.kind == "claimed" and claim.owner_id:
                claimed_owner = claim.owner_id
                self._start_heartbeat(request.invocation_id, claim.owner_id)

        # 8. Approval consumption is atomic and happens only after the
        # idempotency claim, so a replayed request cannot burn a fresh approval.
        if approval_required:
            assert request.approval is not None
            if not self.approvals.consume(
                request.approval.approval_id,
                fingerprint,
                request.invocation_id,
                principal_id=request.principal.principal_id,
            ):
                await self._finish_if_claimed(
                    request, InvocationStatus.CONFLICT, error="approval could no longer be consumed"
                )
                return deny(
                    InvocationStatus.CONFLICT,
                    "Approval could no longer be consumed for this action",
                    decision=decision,
                    event="invocation_conflict",
                )

        # 8b. Re-check live authority and policy after the approval was consumed.
        # Consent never replaces a current capability grant: a revocation that
        # happened while the human was deciding must still block execution.
        recheck = await self._manager_denial(request.principal, manifest)
        if recheck is None:
            recheck = next(
                (
                    f"Missing capabilities: {cap}"
                    for cap in manifest.required_capabilities
                    if not any(
                        _capability_allows(grant, cap)
                        for grant in request.principal.capabilities
                    )
                ),
                None,
            )
        if recheck:
            await self._finish_if_claimed(
                request, InvocationStatus.DENIED, error=recheck
            )
            return deny(InvocationStatus.DENIED, recheck, decision=decision)

        # 9. Checkpoint policy ------------------------------------------------
        checkpoint_id: str | None = None
        if manifest.checkpoint_policy in (
            CheckpointPolicy.REQUIRED,
            CheckpointPolicy.OPTIONAL,
        ):
            required = manifest.checkpoint_policy == CheckpointPolicy.REQUIRED
            try:
                checkpoint_id = await self._create_checkpoint(request, manifest)
                if checkpoint_id is None and required:
                    raise RuntimeError("checkpoint manager returned no checkpoint")
            except Exception as exc:
                self._record_event(
                    request.invocation_id,
                    "checkpoint_failed",
                    {
                        "policy": manifest.checkpoint_policy.value,
                        "error": str(exc),
                        "action_key": manifest.action_key,
                    },
                )
                if required:
                    await self._finish_if_claimed(
                        request, InvocationStatus.FAILED, error=f"Required checkpoint failed: {exc}"
                    )
                    return deny(
                        InvocationStatus.FAILED,
                        f"Required checkpoint failed; execution blocked: {exc}",
                        decision=decision,
                        event="invocation_checkpoint_required_failed",
                    )
                logger.warning(
                    "Optional checkpoint failed for %s: %s", manifest.action_key, exc
                )

        # 10. Execute ---------------------------------------------------------
        self._record_event(
            request.invocation_id,
            "execution_started",
            {
                "action_key": manifest.action_key,
                "principal_id": request.principal.principal_id,
                "effective_risk": effective_risk,
                "checkpoint_id": checkpoint_id,
            },
        )
        try:
            raw = selected_handler(request)
            if inspect.isawaitable(raw):
                remaining = self._remaining_seconds(request.deadline)
                if remaining is None:
                    raw = await raw
                else:
                    raw = await asyncio.wait_for(raw, timeout=remaining)
        except asyncio.TimeoutError:
            status = InvocationStatus.TIMEOUT
            error = "Executor exceeded the invocation deadline"
            await self._finish_if_claimed(
                request, status, error=error, checkpoint_id=checkpoint_id
            )
            return base_result(
                status,
                error=error,
                checkpoint_id=checkpoint_id,
                decision=AuthorizationDecision(
                    **{**decision.__dict__, "status": status}
                ),
            )
        except asyncio.CancelledError:
            await self._finish_if_claimed(
                request,
                InvocationStatus.FAILED,
                error="Executor was cancelled",
                checkpoint_id=checkpoint_id,
            )
            raise
        except Exception as exc:
            logger.exception("Invocation %s failed", request.invocation_id)
            status = InvocationStatus.FAILED
            error = f"{type(exc).__name__}: {exc}"
            await self._finish_if_claimed(
                request, status, error=error, checkpoint_id=checkpoint_id
            )
            return base_result(
                status,
                error=error,
                checkpoint_id=checkpoint_id,
                decision=AuthorizationDecision(
                    **{**decision.__dict__, "status": status}
                ),
            )

        # 11. Verify the reported outcome ------------------------------------
        status, result, error = self._verify_result(raw)
        success = status == InvocationStatus.SUCCESS
        if isinstance(result, dict):
            result_checkpoint = result.get("checkpoint_id")
            if isinstance(result_checkpoint, str) and result_checkpoint:
                checkpoint_id = checkpoint_id or result_checkpoint
        else:
            result = {"value": result} if result is not None else None

        persisted = await self._finish_if_claimed(
            request,
            status,
            result=result,
            error=error,
            checkpoint_id=checkpoint_id,
        )
        if claimed_owner is not None and not persisted:
            # The lease was revoked (for example by stale recovery) while the
            # executor was still running. Its late result cannot be reported as
            # a durable success: the external outcome needs reconciliation.
            self._record_event(
                request.invocation_id,
                "late_result_ignored",
                {
                    "action_key": manifest.action_key,
                    "executor_status": status.value,
                    "owner_id": claimed_owner,
                    "reason": "execution ownership was lost before the result was persisted",
                },
            )
            status = InvocationStatus.INTERRUPTED
            success = False
            error = (
                "Executor result arrived after the invocation lease was revoked; "
                "the external outcome requires manual reconciliation"
            )
        final_decision = AuthorizationDecision(
            **{**decision.__dict__, "allowed": success, "status": status}
        )
        self._record_event(
            request.invocation_id,
            "execution_finished",
            {
                "action_key": manifest.action_key,
                "status": status.value,
                "success": success,
                "error": error,
            },
        )
        audit(
            {
                "event": "invocation_finished",
                "invocation_id": request.invocation_id,
                "action_key": manifest.action_key,
                "principal_id": request.principal.principal_id,
                "tenant_id": request.principal.tenant_id,
                "status": status.value,
                "success": success,
                "effective_risk": effective_risk,
                "checkpoint_id": checkpoint_id,
                "protocol_version": PROTOCOL_VERSION,
            }
        )
        return base_result(
            status,
            success=success,
            result=result,
            error=error,
            checkpoint_id=checkpoint_id,
            decision=final_decision,
        )

    # ------------------------------------------------------------------
    # Reconciliation of indeterminate outcomes
    # ------------------------------------------------------------------
    async def reconcile(self, invocation_id: str) -> ReconciliationDecision | None:
        """Resolve an ``interrupted`` invocation from verified external evidence.

        This never calls the executor: it only asks a registered, read-only
        observer what actually happened. Without an observer or with weak
        evidence the row stays ``interrupted`` for manual review.
        """
        from synapse.security.approval_authority import redact_sensitive

        if self.store is None:
            return None
        record = self.store.get(invocation_id)
        if record is None or record.status != "interrupted":
            return None

        receipt = ExecutionReceipt(
            invocation_id=record.invocation_id,
            action_key=record.action_key,
            executor_identity=record.owner_id,
            external_operation_id=None,
            request_fingerprint=record.fingerprint,
            executed_at=record.heartbeat_at or record.completed_at,
            local_status=record.status,
        )
        observer = self._observers.get(record.action_key)
        if observer is None:
            observation = ExecutionObservation(
                invocation_id=invocation_id,
                verification_status="unverifiable",
                confidence=0.0,
                evidence={"reason": "no state observer registered for this action"},
            )
            decision = ReconciliationDecision(
                invocation_id=invocation_id,
                decision="needs_manual",
                reason="No verifiable observer is registered; manual reconciliation required",
                verification_status=observation.verification_status,
                confidence=observation.confidence,
                manual_review_required=True,
            )
        else:
            raw = observer(receipt)
            observation = await raw if inspect.isawaitable(raw) else raw
            if not isinstance(observation, ExecutionObservation):
                observation = ExecutionObservation(
                    invocation_id=invocation_id,
                    verification_status="unverifiable",
                    confidence=0.0,
                    evidence={"reason": "observer returned an invalid observation"},
                )
            reliable = (
                observation.verification_status == "verified"
                and observation.confidence >= 0.8
            )
            if reliable and observation.observed_external_state.get("success") is True:
                new_status = InvocationStatus.SUCCESS
                reason = "External state confirms the side effect was applied"
            elif reliable and observation.observed_external_state.get("success") is False:
                new_status = InvocationStatus.FAILED
                reason = "External state confirms the side effect was not applied"
            else:
                new_status = None
                reason = (
                    "External outcome could not be verified; manual reconciliation required"
                )
            decision = ReconciliationDecision(
                invocation_id=invocation_id,
                decision=(
                    "confirmed_success"
                    if new_status is InvocationStatus.SUCCESS
                    else "confirmed_failure"
                    if new_status is InvocationStatus.FAILED
                    else "needs_manual"
                ),
                reason=reason,
                verification_status=observation.verification_status,
                confidence=observation.confidence,
                manual_review_required=new_status is None,
            )
            if new_status is not None:
                applied = self.store.apply_reconciliation(
                    invocation_id,
                    status=new_status.value,
                    result={
                        "reconciled": True,
                        "observed_state": redact_sensitive(
                            dict(observation.observed_external_state)
                        ),
                    },
                    error=None if new_status is InvocationStatus.SUCCESS else reason,
                )
                if not applied:
                    decision = ReconciliationDecision(
                        invocation_id=invocation_id,
                        decision="needs_manual",
                        reason="The invocation state changed before reconciliation completed",
                        verification_status=observation.verification_status,
                        confidence=observation.confidence,
                        manual_review_required=True,
                    )

        self.store.record_observation(
            invocation_id,
            verification_status=observation.verification_status,
            confidence=observation.confidence,
            observed_state=redact_sensitive(dict(observation.observed_external_state)),
            evidence=redact_sensitive(dict(observation.evidence)),
            decision={
                "decision": decision.decision,
                "reason": decision.reason,
                "manual_review_required": decision.manual_review_required,
            },
        )
        self._record_event(
            invocation_id,
            "reconciliation_required" if decision.manual_review_required else "reconciliation_decided",
            {
                "decision": decision.decision,
                "reason": decision.reason,
                "verification_status": observation.verification_status,
                "confidence": observation.confidence,
            },
        )
        audit(
            {
                "event": "reconciliation_decided",
                "invocation_id": invocation_id,
                "action_key": record.action_key,
                "decision": decision.decision,
                "verification_status": observation.verification_status,
                "protocol_version": PROTOCOL_VERSION,
            }
        )
        return decision

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    @staticmethod
    def _ledger_key(principal: Principal) -> str:
        """Scope idempotency by tenant, not only by principal name."""
        return f"{principal.tenant_id}:{principal.principal_id}"

    def _from_claim(
        self,
        claim: ClaimResult,
        request: InvocationRequest,
        base_result: Callable[..., InvocationResult],
        deny: Callable[..., InvocationResult],
        decision: AuthorizationDecision,
    ) -> InvocationResult | None:
        if claim.kind == "claimed":
            return None
        if claim.kind == "interrupted" and claim.record is not None:
            record = claim.record
            return base_result(
                InvocationStatus.INTERRUPTED,
                success=False,
                result=record.result(),
                error=record.error
                or "The previous execution was interrupted; its external outcome is unknown and requires manual reconciliation",
                checkpoint_id=record.checkpoint_id,
                decision=AuthorizationDecision(
                    **{**decision.__dict__, "status": InvocationStatus.INTERRUPTED}
                ),
            )
        if claim.kind == "replay" and claim.record is not None:
            record = claim.record
            stored_status = record.status
            try:
                status = InvocationStatus(stored_status)
            except ValueError:
                status = InvocationStatus.FAILED
            if status in (InvocationStatus.INTERRUPTED, InvocationStatus.CANCELLED):
                return base_result(
                    status,
                    success=False,
                    result=record.result(),
                    error=record.error or "The previous execution did not reach a terminal outcome",
                    checkpoint_id=record.checkpoint_id,
                    decision=AuthorizationDecision(
                        **{**decision.__dict__, "status": status}
                    ),
                )
            return base_result(
                status,
                success=status == InvocationStatus.SUCCESS,
                result=record.result(),
                error=record.error,
                checkpoint_id=record.checkpoint_id,
                duplicate=True,
                decision=AuthorizationDecision(
                    **{**decision.__dict__, "status": status}
                ),
            )
        if claim.kind == "in_progress":
            return deny(
                InvocationStatus.CONFLICT,
                "An identical invocation is already running for this idempotency key",
                decision=decision,
                event="invocation_conflict",
            )
        return deny(
            InvocationStatus.CONFLICT,
            claim.reason or "Idempotency key was reused for a different action",
            decision=decision,
            event="invocation_conflict",
        )

    def _start_heartbeat(self, invocation_id: str, owner_id: str) -> None:
        """Keep a long-running execution's lease alive."""
        task = asyncio.create_task(self._heartbeat_loop(invocation_id, owner_id))
        self._active[invocation_id] = {"owner_id": owner_id, "task": task}

    async def _heartbeat_loop(self, invocation_id: str, owner_id: str) -> None:
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval)
                if self.store is None:
                    return
                renewed = await asyncio.to_thread(
                    self.store.heartbeat, invocation_id, owner_id, self.lease_seconds
                )
                if not renewed:
                    self._record_event(
                        invocation_id,
                        "invocation_lease_lost",
                        {
                            "owner_id": owner_id,
                            "reason": "the execution no longer owns the invocation row",
                        },
                    )
                    audit(
                        {
                            "event": "invocation_lease_lost",
                            "invocation_id": invocation_id,
                            "owner_id": owner_id,
                            "protocol_version": PROTOCOL_VERSION,
                        }
                    )
                    return
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - a transient ledger error must not kill execution
            logger.exception("Invocation heartbeat failed for %s", invocation_id)

    async def _stop_heartbeat(self, invocation_id: str) -> str | None:
        entry = self._active.pop(invocation_id, None)
        if entry is None:
            return None
        task = entry["task"]
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        return entry["owner_id"]

    async def _finish_if_claimed(
        self,
        request: InvocationRequest,
        status: InvocationStatus,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        checkpoint_id: str | None = None,
    ) -> bool:
        owner_id = await self._stop_heartbeat(request.invocation_id)
        if self.store is None:
            return False
        try:
            return self.store.finish(
                request.invocation_id,
                status=status.value,
                result=result,
                error=error,
                checkpoint_id=checkpoint_id,
                owner_id=owner_id,
            )
        except Exception:  # pragma: no cover - ledger failure must not fake success
            logger.exception("Failed to persist invocation outcome")
            return False

    async def _manager_denial(
        self, principal: Principal, manifest: ActionManifest
    ) -> str | None:
        """Ask the configured manager as a second, independent check.

        ``synapse.security.CapabilityManager`` exposes ``check_capability``
        with a delegation context. The token-based manager exposes a different
        ``check_capabilities`` contract; we do not guess how to bind it to a
        principal, so the server-resolved principal remains authoritative.
        """
        manager = self.capability_manager
        checker = getattr(manager, "check_capability", None)
        if manager is None or not callable(checker) or not manifest.required_capabilities:
            return None
        context = _Delegation(principal.capabilities)
        try:
            for required in manifest.required_capabilities:
                outcome = checker(context, required)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
                approved = (
                    outcome
                    if isinstance(outcome, bool)
                    else getattr(outcome, "approved", False)
                )
                if not approved:
                    return f"Capability manager denied: {required}"
        except Exception as exc:
            return f"Capability check failed: {exc}"
        return None

    async def _create_checkpoint(
        self, request: InvocationRequest, manifest: ActionManifest
    ) -> str | None:
        manager = self.checkpoint_manager
        if manager is None:
            raise RuntimeError("No checkpoint manager configured")
        state = {
            "action": manifest.action_key,
            "fingerprint": request.fingerprint,
            "params": dict(request.params),
            "resource_scope": list(request.resource_scope),
            **dict(request.checkpoint_state),
        }
        created = manager.create_checkpoint(
            state=state,
            agent_id=request.principal.principal_id,
            session_id=request.session_id or "default",
            task_id=request.task_id,
            run_id=request.run_id,
        )
        if inspect.isawaitable(created):
            created = await created
        if created is None:
            return None
        return str(getattr(created, "checkpoint_id", created))

    @staticmethod
    def _remaining_seconds(deadline: datetime | None) -> float | None:
        if deadline is None:
            return None
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        return (deadline - datetime.now(UTC)).total_seconds()

    @staticmethod
    def _verify_result(raw: Any) -> tuple[InvocationStatus, Any, str | None]:
        """Never turn an executor failure into success."""
        if raw is None:
            return InvocationStatus.FAILED, None, "Executor returned no result"
        if not isinstance(raw, dict):
            return InvocationStatus.SUCCESS, raw, None

        reported = str(raw.get("status", "")).strip().lower()
        if reported:
            mapped = {
                "approval_required": InvocationStatus.APPROVAL_REQUIRED,
                "timeout": InvocationStatus.TIMEOUT,
                "unavailable": InvocationStatus.UNAVAILABLE,
                "unsupported": InvocationStatus.UNSUPPORTED,
                "conflict": InvocationStatus.CONFLICT,
                "denied": InvocationStatus.DENIED,
                "not_found": InvocationStatus.NOT_FOUND,
                "unverified": InvocationStatus.UNVERIFIED,
            }.get(reported)
            if mapped is not None:
                return mapped, raw, raw.get("error") or f"Executor reported {reported}"
            if reported in FAILURE_STATUSES:
                return InvocationStatus.FAILED, raw, raw.get("error") or f"Executor reported {reported}"
        if raw.get("success") is False:
            return (
                InvocationStatus.FAILED,
                raw,
                raw.get("error") or "Executor reported success=False",
            )
        if raw.get("blocked") is True:
            return InvocationStatus.DENIED, raw, raw.get("error") or "Executor blocked the action"
        return InvocationStatus.SUCCESS, raw, None

    def _record_event(
        self, invocation_id: str, event: str, detail: Mapping[str, Any]
    ) -> None:
        if self.store is None:
            return
        try:
            self.store.record_event(invocation_id, event, dict(detail))
        except Exception:  # pragma: no cover - audit failure must not crash a rejection
            logger.exception("Failed to record invocation event %s", event)


def get_invocation_service() -> InvocationService:
    """Return the container-owned service (never a second permission system)."""
    from synapse.runtime.container import get_runtime_container

    service = get_runtime_container().invocation_service
    if service is None:  # pragma: no cover - container always constructs one
        raise InvocationError("Invocation service is not configured")
    return service
