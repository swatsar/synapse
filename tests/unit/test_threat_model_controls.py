"""Code-grounded checks for the controls referenced by the security model.

These tests are read-only: they call pure policy/authorisation helpers and the
existing API-key middleware, never a live server, model, container or network.
They pin the behaviours that ``SECURITY.md`` and
``docs/architecture/security-controls.md`` claim, so documentation drift or a
regression in a control becomes visible in the unit suite.

The tests do not claim that Synapse is secure or compliant; they only verify
the listed mechanisms. Deployment-dependent gaps are recorded in the control
matrix, not hidden behind a passing test.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import Response

from synapse.api.app import api_key_auth
from synapse.api.middleware import make_rate_limit_middleware
from synapse.audit.tenant_audit_chain import TenantAuditChain
from synapse.core.isolation_policy import IsolationEnforcementPolicy, RuntimeIsolationType
from synapse.integrations.control_plane import _assert_non_secret
from synapse.security.approval_authority import redact_sensitive
from synapse.security.capability_manager import CapabilityManager
from synapse.security.execution_guard import ExecutionGuard
from synapse.security.safety_layer import SafetyLayer

pytestmark = pytest.mark.unit


def _request(path: str, headers: dict[str, str] | None = None, local: bool = False) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (name.lower().encode(), value.encode()) for name, value in (headers or {}).items()
        ],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "scheme": "http",
    }
    request = Request(scope)
    if local:
        request.state.synapse_local_access = True
    return request


async def _ok(_request: Request) -> Response:
    return Response("ok", status_code=200)


# ---------------------------------------------------------------------------
# API authentication
# ---------------------------------------------------------------------------


def test_api_key_is_fail_closed_when_configured(monkeypatch):
    monkeypatch.setenv("SYNAPSE_API_KEY", "correct-horse")

    assert asyncio.run(api_key_auth(_request("/api/v1/sessions"), _ok)).status_code == 401
    assert (
        asyncio.run(
            api_key_auth(_request("/api/v1/sessions", {"X-API-Key": "wrong"}), _ok)
        ).status_code
        == 401
    )
    assert (
        asyncio.run(
            api_key_auth(_request("/api/v1/sessions", {"X-API-Key": "correct-horse"}), _ok)
        ).status_code
        == 200
    )
    assert asyncio.run(api_key_auth(_request("/task", {}), _ok)).status_code == 401


def test_api_key_does_not_protect_health_ui_or_local_desktop(monkeypatch):
    """Pin the real scope: this is narrower than "every endpoint except /health"."""

    monkeypatch.setenv("SYNAPSE_API_KEY", "correct-horse")

    assert asyncio.run(api_key_auth(_request("/health"), _ok)).status_code == 200
    assert asyncio.run(api_key_auth(_request("/"), _ok)).status_code == 200
    assert (
        asyncio.run(api_key_auth(_request("/api/v1/sessions", local=True), _ok)).status_code == 200
    )


def test_api_key_is_optional_in_dev_mode(monkeypatch):
    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)

    assert asyncio.run(api_key_auth(_request("/api/v1/sessions"), _ok)).status_code == 200


def test_rate_limit_rejects_over_limit_and_skips_health():
    limiter = make_rate_limit_middleware(requests_per_minute=2)

    assert asyncio.run(limiter(_request("/api/v1/sessions"), _ok)).status_code == 200
    assert asyncio.run(limiter(_request("/api/v1/sessions"), _ok)).status_code == 200
    limited = asyncio.run(limiter(_request("/api/v1/sessions"), _ok))
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "60"

    # Health/completion polling is intentionally not throttled by this limiter.
    assert asyncio.run(limiter(_request("/health"), _ok)).status_code == 200


# ---------------------------------------------------------------------------
# Capability authorisation: manager grant ∩ context restriction
# ---------------------------------------------------------------------------


def test_context_capabilities_cannot_widen_manager_grants():
    manager = CapabilityManager()
    manager.grant("fs:read")

    context = SimpleNamespace(capabilities=["fs:read", "fs:write"])
    assert asyncio.run(manager.check_capability(context, "fs:read")) is True
    # The context lists fs:write, but the manager did not grant it.
    assert asyncio.run(manager.check_capability(context, "fs:write")) is False

    manager.grant("fs:write")
    assert asyncio.run(manager.check_capability(context, "fs:write")) is True
    manager.revoke("fs:write")
    assert asyncio.run(manager.check_capability(context, "fs:write")) is False


# ---------------------------------------------------------------------------
# Isolation and human approval
# ---------------------------------------------------------------------------


def test_isolation_policy_escalates_risk_and_unknown_trust():
    policy = IsolationEnforcementPolicy()

    assert policy.get_required_isolation("trusted", 1) == RuntimeIsolationType.NONE
    assert policy.get_required_isolation("trusted", 2) == RuntimeIsolationType.SUBPROCESS
    assert policy.get_required_isolation("verified", 1) == RuntimeIsolationType.SUBPROCESS
    assert policy.get_required_isolation("unverified", 1) == RuntimeIsolationType.SANDBOX
    assert policy.get_required_isolation("trusted", 3) == RuntimeIsolationType.CONTAINER
    assert policy.get_required_isolation("unknown-trust", 1) == RuntimeIsolationType.CONTAINER


@pytest.mark.asyncio
async def test_execution_guard_blocks_high_risk_without_approval():
    skill = SimpleNamespace(
        manifest=SimpleNamespace(
            name="dangerous",
            required_capabilities=[],
            risk_level=3,
            trust_level="verified",
        )
    )
    guard = ExecutionGuard()

    blocked = await guard.check_execution_allowed(skill, SimpleNamespace(approval_granted=False))
    assert blocked.allowed is False
    assert blocked.requires_approval is True
    assert blocked.required_isolation == RuntimeIsolationType.CONTAINER

    allowed = await guard.check_execution_allowed(skill, SimpleNamespace(approval_granted=True))
    assert allowed.allowed is True


@pytest.mark.asyncio
async def test_safety_layer_flags_dangerous_plan_and_high_risk():
    layer = SafetyLayer()

    dangerous = await layer.evaluate_plan({"id": "p1", "goal": "rm -rf /", "risk_level": 1})
    assert dangerous.safe is False
    assert dangerous.requires_human_approval is True
    assert any(issue["type"] == "dangerous_pattern" for issue in dangerous.issues)

    risky = await layer.evaluate_plan({"id": "p2", "goal": "ordinary work", "risk_level": 3})
    assert risky.safe is True
    assert risky.requires_human_approval is True


# ---------------------------------------------------------------------------
# Secret handling and audit integrity
# ---------------------------------------------------------------------------


def test_redaction_masks_nested_secret_keys_only():
    payload = {
        "api_key": "sk-secret",
        "nested": [{"password": "pw"}, {"note": "visible"}],
        "prompt": "user content",
        "note": "keep me",
    }

    redacted = redact_sensitive(payload)

    assert redacted["api_key"] == "<redacted>"
    assert redacted["nested"][0]["password"] == "<redacted>"
    assert redacted["nested"][1]["note"] == "visible"
    # ``prompt`` is deliberately in the sensitive-marker list; ordinary fields
    # such as ``note`` must pass through unchanged.
    assert redacted["prompt"] == "<redacted>"
    assert redacted["note"] == "keep me"


def test_control_plane_rejects_secret_bearing_declarations():
    for payload in (
        {"api_key": "sk-secret"},
        {"nested": {"token": "t"}},
        {"endpoint": "https://user:password@example.test/mcp"},
        {"url": "https://example.test/mcp?api_key=sk"},
    ):
        with pytest.raises(ValueError):
            _assert_non_secret(payload)

    _assert_non_secret({"endpoint": "https://example.test/mcp", "name": "ok"})


def test_tenant_audit_chain_detects_tampering_and_isolates_tenants():
    chain = TenantAuditChain()
    chain.append("tenant-a", "capability_check", {"allowed": True})
    chain.append("tenant-a", "execution", {"skill": "read"})
    chain.append("tenant-b", "capability_check", {"allowed": True})

    assert chain.verify_chain("tenant-a") is True
    assert chain.verify_chain("tenant-b") is True
    assert chain.get_chain_tail("tenant-a") != chain.get_chain_tail("tenant-b")

    chain.get_chain("tenant-a")[0].event_data["allowed"] = False

    assert chain.verify_chain("tenant-a") is False
    assert chain.verify_chain("tenant-b") is True
