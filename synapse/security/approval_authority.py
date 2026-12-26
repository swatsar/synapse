"""Parameter-bound approvals for platform actions.

Task approvals (``WorkspaceStore.approvals``) are bound to a reviewed plan
hash. Platform actions have no plan, so they use a separate
``action_approvals`` table whose row stores:

* the SHA-256 fingerprint of ``action_type/action_name`` plus exact params;
* the action/manifest version and required capabilities shown to the approver;
* the requesting principal, tenant and workspace;
* an expiry, after which the approval cannot be decided or consumed;
* a durable event log for request/decision/consumption.

The client sends only an ``approval_id``. The server recomputes the fingerprint
from the action it is about to execute and validates every binding again.
Approval consumption is a single conditional UPDATE, so two racing requests
cannot both execute the same approved action. Sensitive values are redacted
before they ever reach this store (and again in the view helpers).
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from synapse.api.workspace_store import WorkspaceStore
from synapse.config.settings import approval_ttl_seconds

PROTOCOL_VERSION: str = "1.0"

_SENSITIVE_MARKERS = (
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "credential",
    "authorization",
    "private_key",
    "access_key",
    "session_key",
    "prompt",
)
_REDACTED = "<redacted>"


def redact_sensitive(value: Any) -> Any:
    """Recursively mask secret-bearing keys before UI/audit rendering."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower().replace("-", "_")
            if any(marker in lowered for marker in _SENSITIVE_MARKERS):
                result[key] = _REDACTED
            else:
                result[key] = redact_sensitive(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact_sensitive(item) for item in value]
    return value


def _expiry(expires_at: str | None) -> datetime | None:
    if not expires_at:
        return None
    try:
        parsed = datetime.fromisoformat(expires_at)
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class ApprovalValidation:
    ok: bool
    reason: str = ""
    record: dict[str, Any] | None = None


class ApprovalAuthority:
    """Thin, typed boundary over the persisted action approvals."""

    def __init__(self, store: WorkspaceStore):
        self.store = store

    def request(
        self,
        *,
        action_key: str,
        fingerprint: str,
        risk_level: int,
        details: dict[str, Any] | None = None,
        requested_by: str | None = None,
        principal_id: str | None = None,
        tenant_id: str | None = None,
        workspace_id: str | None = None,
        manifest_version: str | None = None,
        required_capabilities: tuple[str, ...] | list[str] = (),
        expires_at: str | None = None,
        credential_binding: str | None = None,
    ) -> dict[str, Any]:
        if expires_at is None:
            expires_at = (
                datetime.now(UTC) + timedelta(seconds=approval_ttl_seconds())
            ).isoformat()
        return self.store.create_action_approval(
            action_key=action_key,
            fingerprint=fingerprint,
            risk_level=risk_level,
            details=redact_sensitive(details or {}),
            requested_by=requested_by,
            principal_id=principal_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            manifest_version=manifest_version,
            required_capabilities=required_capabilities,
            expires_at=expires_at,
            credential_binding=credential_binding,
        )

    def approve(
        self, approval_id: str, decided_by: str | None = None
    ) -> dict[str, Any] | None:
        if not self.store.decide_action_approval(approval_id, True, decided_by):
            return None
        return self.store.get_action_approval(approval_id)

    def reject(
        self, approval_id: str, decided_by: str | None = None
    ) -> dict[str, Any] | None:
        if not self.store.decide_action_approval(approval_id, False, decided_by):
            return None
        return self.store.get_action_approval(approval_id)

    def validate(
        self,
        approval_id: str,
        fingerprint: str,
        *,
        workspace_id: str | None = None,
        tenant_id: str | None = None,
        principal_id: str | None = None,
        manifest_version: str | None = None,
        credential_binding: str | None = None,
    ) -> ApprovalValidation:
        record = self.store.get_action_approval(approval_id)
        if record is None:
            return ApprovalValidation(False, "approval does not exist")
        if record["fingerprint"] != fingerprint:
            return ApprovalValidation(
                False,
                "approval does not match the exact action parameters",
                record,
            )
        if principal_id is not None and record.get("principal_id") not in (
            None,
            principal_id,
        ):
            return ApprovalValidation(
                False, "approval belongs to a different principal", record
            )
        details = record.get("details") or {}
        if workspace_id is not None and details.get("workspace_id") not in (
            None,
            workspace_id,
        ):
            return ApprovalValidation(
                False, "approval belongs to a different workspace", record
            )
        if tenant_id is not None and details.get("tenant_id") not in (
            None,
            tenant_id,
        ):
            return ApprovalValidation(
                False, "approval belongs to a different tenant", record
            )
        if record.get("manifest_version") not in (None, manifest_version):
            return ApprovalValidation(
                False, "approval was issued for a different manifest version", record
            )
        recorded_binding = record.get("credential_binding")
        if credential_binding and recorded_binding and not hmac.compare_digest(
            recorded_binding, credential_binding
        ):
            return ApprovalValidation(
                False, "credential changed after approval was issued", record
            )
        expiry = _expiry(record.get("expires_at"))
        if expiry is not None and datetime.now(UTC) >= expiry:
            return ApprovalValidation(False, "approval has expired", record)
        status = record["status"]
        if status == "pending":
            return ApprovalValidation(False, "approval is still pending", record)
        if status == "rejected":
            return ApprovalValidation(False, "approval was rejected", record)
        if status == "consumed" or record.get("consumed_at"):
            return ApprovalValidation(False, "approval was already consumed", record)
        if status != "approved":
            return ApprovalValidation(False, f"approval status is {status}", record)
        return ApprovalValidation(True, "approval matches the action", record)

    def consume(
        self,
        approval_id: str,
        fingerprint: str,
        invocation_id: str,
        *,
        principal_id: str | None = None,
    ) -> bool:
        return self.store.consume_action_approval(
            approval_id,
            fingerprint,
            invocation_id,
            principal_id=principal_id,
        )

    def get(self, approval_id: str) -> dict[str, Any] | None:
        return self.store.get_action_approval(approval_id)

    def list(self, status: str | None = None) -> list[dict[str, Any]]:
        return self.store.list_action_approvals(status)

    def view(
        self, approval_id: str, invocation_store: Any | None = None
    ) -> dict[str, Any] | None:
        """Approver-facing record: redacted details plus execution status."""
        record = self.get(approval_id)
        if record is None:
            return None
        view = dict(record)
        view["details"] = redact_sensitive(record.get("details") or {})
        view["events"] = self.store.approval_events(approval_id)
        expiry = _expiry(record.get("expires_at"))
        view["expired"] = bool(expiry and datetime.now(UTC) >= expiry)
        view["invocation_status"] = None
        if invocation_store is not None and record.get("invocation_id"):
            stored = invocation_store.get(record["invocation_id"])
            view["invocation_status"] = stored.status if stored else "unknown"
        return view

    def list_views(
        self, status: str | None = None, invocation_store: Any | None = None
    ) -> list[dict[str, Any]]:
        return [
            self.view(record["id"], invocation_store)
            for record in self.list(status)
        ]
