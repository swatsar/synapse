"""Normalized usage receipts for each actual provider attempt."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

PROTOCOL_VERSION = "1.0"


@dataclass(frozen=True)
class UsageReceipt:
    invocation_id: str
    provider_attempt_id: str
    tenant_id: str
    workspace_id: str
    provider_id: str
    model_id: str
    provider_request_id: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    billable_units: dict[str, Any] = field(default_factory=dict)
    currency: str = "USD"
    pricing_source: str = "unknown"
    pricing_revision: str = "unknown"
    estimated_usd: float | None = None
    confirmed_usd: float | None = None
    verification_status: str = "unknown"
    recorded_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def pricing_revision() -> str:
    return os.getenv("SYNAPSE_PRICING_REVISION", "unversioned")


def build_receipts(
    *,
    invocation_id: str,
    tenant_id: str,
    workspace_id: str,
    provider_id: str,
    model_id: str,
    result: dict[str, Any],
    reservation_status: str,
    estimated_usd: float,
    attempts: list[dict[str, Any]],
) -> list[UsageReceipt]:
    """One receipt per started provider attempt; never merge attempts."""
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    confirmed = None
    status = "unknown"
    # A bare cost_usd field is not trusted: the adapter must declare provenance.
    if result.get("cost_verified") is True and result.get("cost_usd") is not None:
        try:
            confirmed = float(result["cost_usd"])
            status = "confirmed"
        except (TypeError, ValueError):
            confirmed = None
    source = (
        "provider_receipt"
        if status == "confirmed"
        else "tier_estimate"
        if reservation_status == "estimated"
        else "conservative_unknown_reserve"
    )
    count = max(1, len(attempts) if isinstance(attempts, list) else 1)
    receipts = []
    for index in range(count):
        attempt = attempts[index] if index < len(attempts) and isinstance(attempts, list) else {}
        per_attempt = None
        if confirmed is not None:
            per_attempt = confirmed if count == 1 else None
            attempt_status = "confirmed" if per_attempt is not None else "unknown"
        else:
            per_attempt = estimated_usd if count == 1 else None
            attempt_status = reservation_status if per_attempt is not None else "unknown"
        receipts.append(
            UsageReceipt(
                invocation_id=invocation_id,
                provider_attempt_id=f"{invocation_id}-attempt-{index + 1}",
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                provider_id=str(attempt.get("provider") or provider_id),
                model_id=str(attempt.get("model") or model_id),
                provider_request_id=attempt.get("provider_request_id"),
                input_tokens=int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
                output_tokens=int(
                    usage.get("completion_tokens") or usage.get("output_tokens") or 0
                ),
                billable_units={
                    key: value
                    for key, value in usage.items()
                    if "token" in key or key in {"images", "requests"}
                },
                pricing_source=source,
                pricing_revision=pricing_revision(),
                estimated_usd=per_attempt if attempt_status != "confirmed" else None,
                confirmed_usd=per_attempt if attempt_status == "confirmed" else None,
                verification_status=attempt_status,
            )
        )
    return receipts
