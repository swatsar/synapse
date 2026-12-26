"""Shared principal/workspace scope for core self-development actions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from synapse.cognition.models import CognitionScope

PROTOCOL_VERSION = "1.0"


def development_scope(request: Any, service: Any) -> CognitionScope:
    return CognitionScope(
        tenant_id=str(getattr(request.principal, "tenant_id", "local") or "local"),
        workspace_id=str(
            Path(request.workspace_id or getattr(service, "workspace_root", Path.cwd()))
            .expanduser()
            .resolve()
        ),
        user_id=str(getattr(request.principal, "principal_id", "api-operator") or "api-operator"),
    )


__all__ = ["PROTOCOL_VERSION", "development_scope"]
