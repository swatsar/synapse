"""Server-owned execution context carried through one LLM dispatch."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = "1.0"


@dataclass(frozen=True)
class TenantExecutionContext:
    tenant_id: str
    principal_id: str
    workspace_id: str
    invocation_id: str
    routing_policy: dict[str, Any] = field(default_factory=dict)
    allowed_provider_ids: tuple[str, ...] = ()
    credential_ref: str | None = None
    credential_revision: str | None = None
    model_restrictions: tuple[str, ...] = ()
    local_only: bool = False
    budget_id: str | None = None
    deadline_seconds: float | None = None
    trace_id: str | None = None
    protocol_version: str = PROTOCOL_VERSION

    def allows_provider(self, provider_id: str) -> bool:
        return not self.allowed_provider_ids or provider_id in self.allowed_provider_ids

    def allows_model(self, model_id: str) -> bool:
        return not self.model_restrictions or model_id in self.model_restrictions
