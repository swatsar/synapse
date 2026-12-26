"""Server-resolved principals for the invocation pipeline.

The HTTP layer never accepts an identity, role or capability grant from the
request body. It builds a :class:`~synapse.core.invocation.Principal` from
runtime state instead:

* the authenticated server configuration (local operator / API key holder),
* the capabilities explicitly granted to the process' capability manager,
* the workspace root the runtime was started with.

A caller can therefore downgrade itself only by being configured with fewer
grants. It cannot promote itself by sending JSON.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from synapse.core.invocation import Principal

PROTOCOL_VERSION: str = "1.0"

# These are the capabilities the shipped platform actions need. They are
# seeded once at composition time (``RuntimeContainer``), not granted lazily
# during a check, so a missing grant is visible and testable. Destructive
# actions still require a parameter-bound human approval on top of this.
DEFAULT_OPERATOR_CAPABILITIES: tuple[str, ...] = (
    "fs:read",
    "fs:write",
    "memory:read",
    "memory:write",
    "llm:route",
    "code:analyze",
    "browser:navigate",
    "browser:automation",
    "network:http",
    "patch:apply",
    "slash:execute",
    "learning:export",
    "agent:lifecycle",
    "replication:import",
    "replication:export",
    "provider:write",
    "routing:write",
    "model:write",
    "model:manage",
    "model:download",
    "model:activate",
    "model:train",
    "agent:invoke",
    "node:inspect",
    "profile:read",
    "profile:write",
    "goal:read",
    "goal:manage",
    "computer:inspect",
    "config:write",
    "system:restore",
    "integrations:write",
    "replication:sync",
    "taskboard:read",
    "taskboard:write",
    "taskboard:claim",
    "taskboard:manage",
    "cognition:read",
    "cognition:write",
    "cognition:manage",
    "horizon:read",
    "horizon:write",
    "horizon:manage",
)

# Kept explicit so deployments that separate roles can grant these to a
# dedicated principal instead of the local operator seed.
ELEVATED_CAPABILITIES: tuple[str, ...] = (
    "fs:write",
    "patch:apply",
    "browser:automation",
    "network:http",
)


def granted_capabilities(manager: Any, fallback: Iterable[str] = ()) -> tuple[str, ...]:
    """Read capabilities from whichever capability manager the runtime uses."""
    if manager is None:
        return tuple(fallback)
    getter = getattr(manager, "granted_capabilities", None)
    if callable(getter):
        try:
            return tuple(getter())
        except TypeError:  # pragma: no cover - defensive for older managers
            return tuple(fallback)
    grants = getattr(manager, "_granted_capabilities", None)
    if grants is not None:
        return tuple(sorted(str(item) for item in grants))
    return tuple(fallback)


def operator_principal(
    capability_manager: Any = None,
    *,
    workspace_root: str | Path | None = None,
    principal_id: str = "local-operator",
    role: str = "operator",
    session_id: str | None = None,
    tenant_id: str = "local",
    authenticated: bool = True,
    extra_capabilities: Iterable[str] = (),
) -> Principal:
    """Build the trusted local principal from server state."""
    capabilities = granted_capabilities(capability_manager)
    if capability_manager is None:
        # No manager configured: use the documented default seed. A manager
        # that exists but grants nothing stays empty (deny), never "default".
        capabilities = DEFAULT_OPERATOR_CAPABILITIES
    merged = tuple(dict.fromkeys((*capabilities, *extra_capabilities)))
    return Principal(
        principal_id=principal_id,
        capabilities=merged,
        workspace_root=Path(workspace_root or Path.cwd()),
        role=role,
        tenant_id=tenant_id,
        session_id=session_id,
        authenticated=authenticated,
    )


def service_principal(capability_manager: Any = None) -> Principal:
    """Identity for orchestrator-mediated task execution.

    The task path already enforces plan approval in the orchestrator; it is a
    server-internal caller, not a client-supplied identity.
    """
    return operator_principal(
        capability_manager,
        principal_id="orchestrator/service",
        role="service",
    )
