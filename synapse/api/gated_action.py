"""Shared helpers for HTTP routes that go through the invocation gate.

Keeping this translation in one place guarantees that a rejected or failed
invocation is never reported as HTTP success and that every successful
mutation carries its authoritative invocation receipt.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from synapse.core.invocation import (
    ApprovalReference,
    InvocationRequest,
    InvocationResult,
    InvocationStatus,
    action_fingerprint,
)
from synapse.security.principal import operator_principal

PROTOCOL_VERSION = "1.0"


def invocation_http_error(result: InvocationResult) -> HTTPException:
    """Translate a non-successful invocation into an honest HTTP error."""
    payload: dict[str, Any] = {
        "status": result.status.value,
        "error": result.error,
        "requires_approval": bool(result.requires_approval),
        "invocation_id": result.invocation_id,
    }
    if isinstance(result.result, dict):
        for key in ("approval_id", "fingerprint", "action_key", "risk_level"):
            if key in result.result:
                payload[key] = result.result[key]
    status = result.status
    if status in (InvocationStatus.DENIED, InvocationStatus.APPROVAL_REQUIRED):
        return HTTPException(status_code=403, detail=payload)
    if status in (InvocationStatus.UNSUPPORTED, InvocationStatus.NOT_FOUND):
        return HTTPException(status_code=404, detail=payload)
    if status is InvocationStatus.CONFLICT:
        return HTTPException(status_code=409, detail=payload)
    if status is InvocationStatus.UNAVAILABLE:
        return HTTPException(status_code=503, detail=payload)
    if status is InvocationStatus.TIMEOUT:
        return HTTPException(status_code=504, detail=payload)
    return HTTPException(status_code=400, detail=payload)


async def invoke_gated_action(
    action_type: str,
    action_name: str,
    params: dict[str, Any] | None = None,
    *,
    idempotency_key: str | None = None,
    approval_id: str | None = None,
    scope: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Invoke one registered action for the local operator and return its receipt."""
    from synapse.api.invocation_service import get_invocation_service

    service = get_invocation_service()
    payload = dict(params or {})
    approval = None
    if approval_id:
        approval = ApprovalReference(
            approval_id=approval_id,
            fingerprint=action_fingerprint(action_type, action_name, payload),
        )
    result = await service.invoke(
        InvocationRequest(
            principal=operator_principal(
                service.capability_manager,
                workspace_root=service.workspace_root,
                principal_id="api-operator",
                role="operator",
            ),
            action_type=action_type,
            action_name=action_name,
            params=payload,
            idempotency_key=idempotency_key,
            approval=approval,
            resource_scope=scope,
            workspace_id=str(service.workspace_root),
        )
    )
    if not result.success:
        raise invocation_http_error(result)
    body = dict(result.result or {})
    body["invocation_receipt"] = dict(result.receipt)
    return body


__all__ = ["invocation_http_error", "invoke_gated_action", "PROTOCOL_VERSION"]
