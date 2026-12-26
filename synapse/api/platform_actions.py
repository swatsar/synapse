"""Server-owned manifests and handlers for platform actions.

This is the allow-list the unified invocation pipeline consults. Registering
an action here is what makes it executable; adding an HTTP route is not
enough. Every manifest states, on the server:

* required capabilities,
* effective risk,
* whether a parameter-bound human approval is mandatory,
* the checkpoint policy,
* whether an idempotency key is mandatory,
* whether every resource path must stay inside the workspace.

Handlers are thin adapters around the existing subsystems. They never perform
their own authorization decisions and never accept a client-supplied approval
flag.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from fastapi import HTTPException

from synapse.config.settings import approval_risk_threshold
from synapse.api.workspace_store import new_id
from synapse.core.invocation import (
    ActionManifest,
    CheckpointPolicy,
    InvocationRequest,
)
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES

PROTOCOL_VERSION: str = "1.0"

# Supplementary in-process view of active training jobs; persistence and
# cross-process exclusivity remain in TrainingJobs and TrainingLock.
_ACTIVE_JOB_WORKSPACES: set[str] = set()

BROWSER_READ_ONLY = ("navigate", "screenshot", "scrape", "wait", "scroll")
BROWSER_MUTATING = ("click", "fill", "evaluate")

# Slash commands that reach another executor are refused here so the target
# action's own manifest, capabilities and approval still apply. /help and
# /audit remain available because they are read-only.
_SLASH_RISK = {
    "help": 1,
    "audit": 1,
    "memory": 2,
    "review": 1,
    "model": 1,
    "diff": 1,
    "bench": 2,
    "skills": 1,
    "patch": 1,
    "ast": 1,
    "browser": 1,
    "sft": 1,
    "dpo": 1,
    "optimize": 3,
    "status": 1,
    "commands": 1,
    "route": 1,
    "patterns": 1,
    "goal": 3,
    "agents": 3,
    "agent": 3,
    "train": 3,
}


# ----------------------------------------------------------------------
# Handlers
# ----------------------------------------------------------------------
def _security_audit(
    request: InvocationRequest, workspace_root: str | Path | None = None
) -> dict[str, Any]:
    from synapse.security.audit_scanner import get_security_auditor

    auditor = get_security_auditor(workspace_root)
    report = auditor.run_audit(str(request.params.get("target_dir", ".")))
    return report.to_dict()


async def _skill(request: InvocationRequest) -> dict[str, Any]:
    from synapse.skills.library import get_skill_library

    skill = get_skill_library().get(request.action_name)
    if skill is None:
        return {
            "status": "unsupported",
            "success": False,
            "error": f"Skill '{request.action_name}' is no longer registered",
        }
    params = request.params.get("params") or {}
    if not isinstance(params, dict):
        return {"success": False, "error": "Skill parameters must be an object"}
    return await skill.execute(dict(params))


async def _slash(request: InvocationRequest) -> dict[str, Any]:
    from synapse.interfaces.slash_engine import get_slash_engine

    command_line = str(request.params.get("command_line", "")).strip()
    parts = command_line.split()
    name = parts[0].lstrip("/").lower() if parts else ""
    if name == "skills" and len(parts) > 1 and parts[1].lower() == "run":
        return {
            "status": "unsupported",
            "success": False,
            "error": (
                "Direct skill execution through /skills run is disabled. "
                "Use /api/v1/platform/skills/{skill_id}/execute so the skill "
                "manifest, capabilities and approval apply."
            ),
        }
    if name == "browser" and len(parts) > 1:
        return {
            "status": "unsupported",
            "success": False,
            "error": (
                "Browser navigation through /browser is disabled. "
                "Use /api/v1/platform/browser/execute so the action manifest "
                "and approval apply."
            ),
        }
    result = await get_slash_engine().execute(command_line)
    return result.to_dict()


async def _browser(request: InvocationRequest) -> dict[str, Any]:
    from synapse.integrations.browser_controller import get_browser_controller

    controller = get_browser_controller()
    result = await controller.execute(
        action=str(request.params.get("action")),
        url=request.params.get("url"),
        selector=request.params.get("selector"),
        value=request.params.get("value"),
        timeout=request.params.get("timeout"),
    )
    return result.to_dict()


# Generation knobs that may cross the network boundary. A client cannot pass
# api keys, credentials or arbitrary provider options through this action.
_ALLOWED_LLM_PARAMS = frozenset(
    {"temperature", "max_tokens", "top_p", "n", "stop", "timeout", "refresh"}
)
_COST_TIERS = ("free", "low", "medium", "high")


def _llm_failure(error: str) -> dict[str, Any]:
    """Return a failure without echoing prompts, keys or provider internals."""
    return {
        "success": False,
        "status": "failed",
        "error": str(error)[:500],
        "content": "",
        "model_used": None,
        "provider_used": None,
        "route_decision": None,
        "usage": {},
        "attempts": [],
        "protocol_version": PROTOCOL_VERSION,
    }


async def _llm_route_execute(
    request: InvocationRequest,
    router: Any | None = None,
    budget_ledger: Any | None = None,
) -> dict[str, Any]:
    """Execute one LLM completion through OmniRouter under the unified gate.

    Server policy is applied before any outbound call: local-only wins over a
    client requirement, the configured cost tier cap is enforced on the routing
    decision, and only a small parameter whitelist reaches the provider.
    """
    from synapse.config.settings import local_only_enabled

    if router is None:
        router = getattr(request, "_router", None)
    if router is None:
        service = getattr(request, "_service", None)
        if service is not None:
            router = getattr(service, "omnirouter", None)
    if router is None:
        app = getattr(request, "_app", None)
        if app is not None:
            container = getattr(getattr(app, "state", None), "container", None)
            if container is not None:
                router = getattr(container, "omnirouter", None)
            if router is None:
                router = getattr(getattr(app, "state", None), "omnirouter", None)
    if router is None:
        from synapse.llm.omnirouter import get_omnirouter

        router = get_omnirouter()

    task_description = str(request.params.get("task", ""))
    prompt = request.params.get("prompt")
    raw_requirements = request.params.get("requirements") or {}
    raw_params = request.params.get("parameters") or {}
    if not isinstance(raw_requirements, dict) or not isinstance(raw_params, dict):
        return _llm_failure("requirements and parameters must be objects")

    requirements = dict(raw_requirements)
    if local_only_enabled():
        requirements["local_only"] = True
    # Never let a client smuggle credentials or provider options into the call.
    params = {key: value for key, value in raw_params.items() if key in _ALLOWED_LLM_PARAMS}

    # Resolve the route before any outbound call so local-only and cost policy
    # can block it while the decision is still cheap and reversible.
    try:
        decision = router.route(task_description, requirements)
    except Exception as exc:
        return _llm_failure(f"routing refused: {type(exc).__name__}")
    tier = str(getattr(decision.cost_tier, "value", decision.cost_tier)).lower()
    # Tenant-scoped provider visibility: a profile explicitly owned by another
    # tenant must never be selected, even if the router produced that decision.
    from synapse.api.routes.providers import provider_service

    profile = await _maybe_await(
        provider_service.registry.get(
            str(getattr(decision, "provider", "")),
            tenant_id=request.principal.tenant_id,
        )
    )
    if profile is None:
        any_profile = await _maybe_await(
            provider_service.registry.get(str(getattr(decision, "provider", "")))
        )
        if any_profile is not None:
            return {
                "success": False,
                "status": "denied",
                "error": "the selected provider is not visible to this tenant",
            }

    max_tier = os.getenv("SYNAPSE_LLM_MAX_COST_TIER", "").strip().lower()
    if max_tier in _COST_TIERS:
        if tier in _COST_TIERS and _COST_TIERS.index(tier) > _COST_TIERS.index(max_tier):
            return _llm_failure("route exceeds the configured cost budget")

    reservation = None
    if budget_ledger is not None:
        from synapse.budget.ledger import BudgetExceeded

        try:
            reservation = budget_ledger.reserve(
                tenant_id=request.principal.tenant_id,
                invocation_id=request.invocation_id,
                action_key=request.action_key,
                provider=getattr(decision, "provider", None),
                model=getattr(decision, "model", None),
                cost_tier=tier,
                principal_id=request.principal.principal_id,
                workspace_id=str(request.principal.workspace_root),
            )
        except BudgetExceeded as exc:
            return {"success": False, "status": "denied", "error": str(exc)[:300]}

    from datetime import UTC, datetime

    from synapse.llm.provider_context import TenantExecutionContext

    visible = await _maybe_await(
        provider_service.registry.list(tenant_id=request.principal.tenant_id)
    )
    allowed = tuple(sorted(item.id for item in visible)) if visible else ()
    tenant_context = TenantExecutionContext(
        tenant_id=request.principal.tenant_id,
        principal_id=request.principal.principal_id,
        workspace_id=str(request.principal.workspace_root),
        invocation_id=request.invocation_id,
        routing_policy={"requirements": dict(requirements)},
        allowed_provider_ids=allowed,
        credential_ref=(profile.credential_ref if profile else None),
        credential_revision=str(profile.metadata.get("revision", "1")) if profile else None,
        local_only=local_only_enabled(),
        budget_id=(reservation.budget_id if reservation else None),
        deadline_seconds=(
            request.deadline.timestamp() - datetime.now(UTC).timestamp()
            if request.deadline
            else None
        ),
        trace_id=request.trace_id,
    )

    try:
        result = await router.execute(
            task_description=task_description,
            prompt=prompt,
            requirements=requirements,
            tenant_context=tenant_context,
            **params,
        )
    except Exception as exc:  # network/timeout errors stay opaque to the client
        if reservation is not None:
            budget_ledger.mark_unknown(
                request.invocation_id, f"provider exception: {type(exc).__name__}"
            )
        return _llm_failure(f"provider call failed: {type(exc).__name__}")

    if reservation is not None:
        from synapse.budget.receipts import build_receipts

        usage = result.get("usage") or {}
        attempts = result.get("attempts") or []
        provider_retries = max(0, len(attempts)) if result.get("success") else 0
        receipts = build_receipts(
            invocation_id=request.invocation_id,
            tenant_id=request.principal.tenant_id,
            workspace_id=str(request.principal.workspace_root),
            provider_id=str(getattr(decision, "provider", "") or "unknown"),
            model_id=str(getattr(decision, "model", "") or "unknown"),
            result=result,
            reservation_status=reservation.cost_status,
            estimated_usd=reservation.reserved_usd,
            attempts=attempts if isinstance(attempts, list) else [],
        )
        all_confirmed = all(
            item.verification_status == "confirmed" and item.confirmed_usd is not None
            for item in receipts
        )
        if all_confirmed:
            actual = sum(item.confirmed_usd or 0.0 for item in receipts)
            final_status = "confirmed"
        elif result.get("success") and usage and reservation.cost_status != "unknown":
            actual = sum(
                item.estimated_usd or 0.0
                for item in receipts
                if item.verification_status == "estimated"
            )
            final_status = "estimated"
        else:
            actual = None
            final_status = "unknown"
        budget_ledger.settle(
            request.invocation_id,
            actual_usd=actual,
            usage={
                **(usage if isinstance(usage, dict) else {}),
                "receipts": [item.to_dict() for item in receipts],
                "pricing_revision": receipts[0].pricing_revision,
            },
            provider_retries=provider_retries,
            cost_status=final_status,
        )

    # Keep only fields the API documents. Provider attempts can contain model
    # endpoints and error bodies; neither belongs in an invocation receipt.
    attempts = [
        {
            "provider": item.get("provider"),
            "model": item.get("model"),
            "duration": item.get("duration"),
        }
        for item in (result.get("attempts") or [])
        if isinstance(item, dict)
    ]
    return {
        "success": bool(result.get("success")),
        "status": "success" if result.get("success") else "failed",
        "error": None if result.get("success") else result.get("error"),
        "content": result.get("content", ""),
        "model_used": result.get("model_used"),
        "provider_used": result.get("provider_used"),
        "route_decision": result.get("route_decision"),
        "usage": result.get("usage") or {},
        "attempts": attempts,
        "duration_seconds": result.get("duration_seconds", 0),
        "total_duration_seconds": result.get("total_duration_seconds", 0),
        **(
            {
                "budget_reserved_usd": reservation.reserved_usd,
                "budget_cost_status": reservation.cost_status,
            }
            if reservation is not None
            else {}
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


def _validate_provider_endpoint(base_url: str | None, local_only: bool) -> str | None:
    """Reject arbitrary endpoints and DNS/address tricks before any secret is sent."""
    from ipaddress import ip_address
    from urllib.parse import urlsplit

    import socket

    if not base_url:
        return None  # adapter default (local or shipped provider) is acceptable
    parts = urlsplit(base_url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return "base_url must be an http(s) URL with a host"
    if parts.username or parts.password:
        return "credentials in base_url are not allowed"
    host = parts.hostname.lower()
    allowed = {
        item.strip().lower()
        for item in os.getenv(
            "SYNAPSE_PROVIDER_ALLOWED_HOSTS",
            "localhost,127.0.0.1,::1,api.anthropic.com,api.openai.com",
        ).split(",")
        if item.strip()
    }
    if local_only and host not in {"localhost", "127.0.0.1", "::1"}:
        return "local-only policy forbids a non-loopback provider endpoint"
    if host not in allowed:
        return "provider endpoint is not on the network allow-list"
    try:
        address = ip_address(socket.gethostbyname(host))
    except Exception:
        return "provider endpoint could not be resolved"
    if address.is_private and not address.is_loopback:
        return "provider endpoint resolves to a private address"
    return None


async def _provider_secret(
    request: InvocationRequest,
    credentials: Any,
    *,
    purpose: str,
    require_secret: bool = True,
) -> tuple[str | None, str | None]:
    from synapse.llm.credentials.staging import claim_staged_secret

    params = request.params
    token = getattr(request, "secret_handoff", None)
    secret = None
    if token:
        claimed = await claim_staged_secret(
            credentials,
            token,
            purpose=purpose,
            principal_id=request.principal.principal_id,
            expected_binding=request.credential_binding,
        )
        if claimed is None:
            return None, (
                "staged credential is expired, already consumed or no longer matches "
                "the approved binding; submit the request again"
            )
        secret = claimed[0]
    if "api_key" in params:
        return None, "raw api_key is not accepted in invocation parameters"
    if (
        require_secret
        and params.get("auth_type", "api_key") != "none"
        and not (secret or params.get("credential_ref"))
    ):
        return None, "an authenticated provider requires a staged secret or credential_ref"
    return secret, None


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _personal_store(service: Any | None):
    approvals = getattr(service, "approvals", None) if service else None
    return getattr(approvals, "store", None)


def _owner_id(request: InvocationRequest) -> str:
    return f"{request.principal.tenant_id}:{request.principal.principal_id}"


def _validate_milestone_dag(milestones: list[Any]) -> tuple[dict[str, dict], str | None]:
    """Return indexed milestones and an error for duplicates/missing/cycles."""
    index: dict[str, dict] = {}
    for item in milestones:
        if isinstance(item, str):
            item = {"id": item, "action": "computer/inspect", "depends_on": []}
        if not isinstance(item, dict) or not item.get("id"):
            return {}, "each milestone needs an id"
        if item["id"] in index:
            return {}, f"duplicate milestone id: {item['id']}"
        index[item["id"]] = item
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> str | None:
        if node in visiting:
            return f"cycle at milestone {node}"
        if node in visited:
            return None
        visiting.add(node)
        for dep in index[node].get("depends_on") or []:
            if dep not in index:
                return f"missing dependency {dep}"
            error = visit(dep)
            if error:
                return error
        visiting.remove(node)
        visited.add(node)
        return None

    for node in index:
        error = visit(node)
        if error:
            return {}, error
    return index, None


async def _memory_personal_create(request: InvocationRequest, service=None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "memory store is unavailable"}
    params = request.params
    record = store.create_personal_memory(
        {
            "memory_id": str(params.get("memory_id") or new_id("mem")),
            "owner_id": _owner_id(request),
            "tenant_id": request.principal.tenant_id,
            "workspace_id": str(params.get("workspace_id") or request.principal.workspace_root),
            "memory_type": str(params.get("memory_type", "semantic")),
            "content": str(params.get("content", "")),
            "provenance": str(params.get("provenance", "agent_inferred")),
            "source_identity": str(params.get("source_identity", "unknown")),
            "source_context": params.get("source_context") or {},
            "confidence": float(params.get("confidence", 0.5)),
            "verification_status": str(params.get("verification_status", "unverified")),
            "visibility": str(params.get("visibility", "private")),
            "retention_policy": str(params.get("retention_policy", "session")),
        }
    )
    return {"success": True, "memory": record}


async def _memory_personal_list(request: InvocationRequest, service=None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "memory store is unavailable"}
    params = request.params
    return {
        "success": True,
        "memories": store.list_personal_memories(
            _owner_id(request),
            memory_type=params.get("memory_type"),
            workspace_id=params.get("workspace_id"),
            limit=int(params.get("limit", 100)),
        ),
    }


async def _memory_personal_get(request: InvocationRequest, service=None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "memory store is unavailable"}
    memory = store.get_personal_memory(
        str(request.params.get("memory_id", "")), owner_id=_owner_id(request)
    )
    if memory is None:
        return {"success": False, "status": "not_found", "error": "Memory not found"}
    return {"success": True, "memory": memory}


async def _memory_personal_search(request: InvocationRequest, service=None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "memory store is unavailable"}
    params = request.params
    return {
        "success": True,
        "memories": store.search_personal_memories(
            _owner_id(request),
            str(params.get("query", "")),
            memory_type=params.get("memory_type"),
            workspace_id=params.get("workspace_id"),
            limit=int(params.get("limit", 10)),
        ),
    }


async def _memory_personal_update(request: InvocationRequest, service=None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "memory store is unavailable"}
    params = dict(request.params)
    memory_id = params.pop("memory_id", "")
    updated = store.update_personal_memory(str(memory_id), _owner_id(request), params)
    if updated is None:
        return {"success": False, "status": "not_found", "error": "Memory not found"}
    return {"success": True, "memory": updated}


async def _memory_personal_delete(request: InvocationRequest, service=None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "memory store is unavailable"}
    deleted = store.delete_personal_memory(
        str(request.params.get("memory_id", "")), _owner_id(request)
    )
    if not deleted:
        return {"success": False, "status": "not_found", "error": "Memory not found"}
    return {"success": True, "deleted": True}


async def _memory_personal_export(request: InvocationRequest, service=None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "memory store is unavailable"}
    return {"success": True, "export": store.export_personal_memories(_owner_id(request))}


async def _profile_get(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "profile store is unavailable"}
    owner = _owner_id(request)
    profile = store.get_owner_profile(owner) or {
        "owner_id": owner,
        "display_name": request.principal.principal_id,
        "preferences": {},
        "projects": [],
        "allowed_tools": [],
    }
    return {"success": True, "profile": profile}


async def _profile_update(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "profile store is unavailable"}
    params = request.params
    profile = store.upsert_owner_profile(
        _owner_id(request),
        display_name=str(params.get("display_name", "")),
        preferences=(
            params.get("preferences") if isinstance(params.get("preferences"), dict) else None
        ),
        projects=params.get("projects") if isinstance(params.get("projects"), list) else None,
        allowed_tools=(
            params.get("allowed_tools") if isinstance(params.get("allowed_tools"), list) else None
        ),
    )
    return {"success": True, "profile": profile}


async def _goal_create(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "goal store is unavailable"}
    params = request.params
    description = str(params.get("description", "")).strip()
    if not description:
        return {"success": False, "error": "goal description is required"}
    goal = store.create_personal_goal(
        {
            "goal_id": str(params.get("goal_id") or new_id("goal")),
            "owner_id": _owner_id(request),
            "description": description,
            "desired_outcome": str(params.get("desired_outcome", "")),
            "acceptance_criteria": list(params.get("acceptance_criteria") or []),
            "constraints": list(params.get("constraints") or []),
            "deadline": params.get("deadline"),
            "priority": str(params.get("priority", "medium")),
            "milestones": list(params.get("milestones") or []),
            "dependency_graph": params.get("dependency_graph") or {},
            "budget_usd": float(params.get("budget_usd", 0)),
            "required_approvals": list(params.get("required_approvals") or []),
        }
    )
    return {"success": True, "goal": goal}


async def _goal_get(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "goal store is unavailable"}
    goal = store.get_personal_goal(
        str(request.params.get("goal_id", "")), owner_id=_owner_id(request)
    )
    if goal is None:
        return {"success": False, "status": "not_found", "error": "Goal not found"}
    return {
        "success": True,
        "goal": goal,
        "events": store.personal_goal_events(goal["goal_id"]),
    }


async def _goal_list(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "goal store is unavailable"}
    return {"success": True, "goals": store.list_personal_goals(_owner_id(request))}


async def _goal_update(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "goal store is unavailable"}
    params = request.params
    goal = store.update_personal_goal(
        str(params.get("goal_id", "")),
        _owner_id(request),
        {key: value for key, value in params.items() if key != "goal_id"},
        str(params.get("event", "goal_updated")),
    )
    if goal is None:
        return {"success": False, "status": "not_found", "error": "Goal not found"}
    return {"success": True, "goal": goal}


async def _goal_decide(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    """Terminal goal transitions require explicit approval."""
    return await _goal_update(request, service)


async def _goal_run(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    """Execute the next ready milestone of a durable goal through the real gate."""
    from datetime import UTC, datetime, timedelta

    from synapse.core.invocation import InvocationRequest as NestedRequest

    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "goal store is unavailable"}
    params = request.params
    goal = store.get_personal_goal(str(params.get("goal_id", "")), owner_id=_owner_id(request))
    if goal is None:
        return {"success": False, "status": "not_found", "error": "Goal not found"}
    milestones, error = _validate_milestone_dag(goal["milestones"])
    if error:
        return {"success": False, "status": "denied", "error": f"invalid dependency graph: {error}"}
    completed = {
        item.get("milestone_id")
        for item in goal["evidence"]
        if isinstance(item, dict)
        and item.get("verification", {}).get("decision") == "confirmed_success"
    }
    ready = [
        milestone
        for milestone in milestones.values()
        if milestone["id"] not in completed
        and all(dep in completed for dep in (milestone.get("depends_on") or []))
    ]
    if not ready:
        return {
            "success": False,
            "status": "conflict",
            "error": "no milestone is ready; dependencies are incomplete",
        }
    milestone = ready[0]
    action_key = str(milestone.get("action") or "computer/inspect")
    if action_key not in {"computer/inspect", "project/milestone", "code/status"}:
        return {
            "success": False,
            "status": "denied",
            "error": f"unsupported milestone action: {action_key}",
        }
    needed_capability = "computer:inspect" if action_key == "computer/inspect" else "code:analyze"
    if needed_capability not in request.principal.capabilities:
        return {
            "success": False,
            "status": "denied",
            "error": f"principal lacks {needed_capability} for this milestone",
        }
    generation = int(goal.get("execution_generation", 0))
    work_engine = getattr(service, "work_engine", None)
    work_task_id = f"goal-task:{goal['goal_id']}:{milestone['id']}:{generation}"
    if work_engine is not None:
        try:
            from synapse.work.models import Run, Task

            await work_engine.create_task(
                Task(id=work_task_id, title=f"Goal {goal['goal_id']}: {milestone['id']}")
            )
            await work_engine.create_run(Run(id=f"{work_task_id}:run", task_id=work_task_id))
        except Exception:
            # A replay after restart may find the durable task already present.
            pass

    deadline = request.deadline or datetime.now(UTC) + timedelta(seconds=30)
    if action_key == "project/milestone":
        nested_action_type, nested_action_name = "project", "milestone"
        nested_params = {
            "analysis_id": str(milestone.get("analysis_id") or ""),
            "kind": str(milestone.get("milestone_kind") or "structure"),
        }
    elif action_key == "code/status":
        nested_action_type, nested_action_name = "code", "status"
        nested_params = {
            "task_id": str(milestone.get("task_id") or ""),
            "stage": str(milestone.get("stage") or ""),
        }
    else:
        nested_action_type, nested_action_name = "computer", "inspect"
        nested_params = {}
    nested = await service.invoke(
        NestedRequest(
            principal=request.principal,
            action_type=nested_action_type,
            action_name=nested_action_name,
            params=nested_params,
            idempotency_key=f"goal:{goal['goal_id']}:{milestone['id']}:{generation}",
            deadline=deadline,
            task_id=goal["goal_id"],
            trace_id=request.trace_id,
        )
    )
    evidence_item = {
        "milestone_id": milestone["id"],
        "action": action_key,
        "invocation_id": nested.invocation_id,
        "receipt": nested.receipt,
        "result": nested.result,
        "verification": {
            "decision": "confirmed_success" if nested.success else "confirmed_failure",
            "status": nested.status.value,
        },
        "duplicate": nested.duplicate,
        "executed_at": datetime.now(UTC).isoformat(),
    }
    all_done = completed | {milestone["id"]}
    finished = len(all_done) >= len(milestones)
    patch = {
        "status": "completed" if finished else "in_progress",
        "progress": round(len(all_done) / max(1, len(milestones)), 3),
        "evidence": [*goal["evidence"], evidence_item],
        "execution_generation": generation + 1,
    }
    updated = store.update_personal_goal(
        goal["goal_id"], _owner_id(request), patch, "milestone_executed"
    )
    if work_engine is not None:
        try:
            from synapse.work.models import WorkStatus

            await work_engine.transition_task(
                work_task_id,
                WorkStatus.COMPLETED if nested.success else WorkStatus.FAILED,
                reason=f"goal milestone {milestone['id']}",
            )
        except Exception:
            pass
    return {
        "success": nested.success,
        "status": "success" if nested.success else nested.status.value,
        "goal": updated,
        "execution": nested.to_dict(),
        "milestone_id": milestone["id"],
    }


def _project_stable_id(prefix: str, owner: str, digest: str) -> str:
    token = hashlib.sha256(f"{owner}|{digest}|{prefix}".encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{token}"


async def _project_analyze(
    request: InvocationRequest, service: Any | None = None
) -> dict[str, Any]:
    """Analyse an allowed folder with resumable, durable workflow state.

    Project snapshot, analysis run, memory record, goal record and invocation
    receipts are distinct. Memory/goal are written only through nested
    invocations with IDs and keys derived from the snapshot digest, so a retry
    or a restart resumes instead of duplicating records.
    """
    import hashlib as _hashlib
    from dataclasses import replace

    from synapse.api.project_analysis import (
        ANALYSIS_RECIPE_VERSION,
        ProjectAnalysisDenied,
        ProjectSnapshot,
        analyze_with_snapshot,
        stable_project_id,
    )
    from synapse.api.project_semantics import semantic_review
    from synapse.core.invocation import InvocationRequest as NestedRequest

    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "personal store is unavailable"}
    workspace_root = (
        Path(getattr(service, "workspace_root", None) or Path.cwd()).expanduser().resolve()
    )
    params = request.params
    target = Path(str(params.get("target_dir") or workspace_root)).expanduser()
    if not target.is_absolute():
        target = workspace_root / target
    owner = _owner_id(request)
    project_id = stable_project_id(
        tenant_id=request.principal.tenant_id,
        owner_id=owner,
        workspace_root=workspace_root,
        target=target,
    )
    try:
        summary, snapshot = analyze_with_snapshot(
            target,
            workspace_root,
            include_git=bool(params.get("include_git", False)),
            project_id=project_id,
        )
    except ProjectAnalysisDenied as exc:
        return {"success": False, "status": "denied", "error": str(exc)}

    analysis_id = _project_stable_id("pa", owner, snapshot.digest)
    existing = store.get_project_analysis(analysis_id)
    if existing is not None and existing["status"] == "complete":
        payload = dict(existing["result"])
        payload["duplicate"] = True
        payload["analysis_id"] = analysis_id
        return payload

    # Re-scan immediately before any write: a changed project must produce a
    # new snapshot version, never a stale result attributed to new files.
    try:
        _, fresh_snapshot = analyze_with_snapshot(
            target,
            workspace_root,
            include_git=bool(params.get("include_git", False)),
            project_id=project_id,
        )
    except ProjectAnalysisDenied as exc:
        return {"success": False, "status": "denied", "error": str(exc)}
    if fresh_snapshot.digest != snapshot.digest:
        if existing is not None:
            store.update_project_analysis(
                analysis_id,
                {"status": "snapshot_changed", "error": "files_changed_during_analysis"},
                "snapshot_changed",
            )
        return {
            "success": False,
            "status": "snapshot_changed",
            "error": "project files changed during analysis; retry to create a new snapshot",
            "analysis_id": analysis_id,
            "protocol_version": PROTOCOL_VERSION,
        }

    previous = store.latest_project_analysis(owner, str(target))
    previous_snapshot = None
    if previous is not None and previous.get("snapshot") and previous["analysis_id"] != analysis_id:
        try:
            previous_snapshot = ProjectSnapshot.from_dict(previous["snapshot"])
        except (KeyError, TypeError, ValueError):
            previous_snapshot = None
    changes = snapshot.changes_from(previous_snapshot)

    if existing is None:
        existing = store.create_project_analysis(
            {
                "analysis_id": analysis_id,
                "owner_id": owner,
                "tenant_id": request.principal.tenant_id,
                "workspace_id": str(workspace_root),
                "target_dir": str(target),
                "snapshot_digest": snapshot.digest,
                "snapshot": snapshot.to_dict(),
                "project_id": project_id,
                "recipe_version": ANALYSIS_RECIPE_VERSION,
                "workspace_path": snapshot.workspace_path,
                "status": "scanning",
            }
        )

    semantic = await semantic_review(summary, target, router=getattr(service, "omnirouter", None))
    summary = replace(summary, semantic_status=semantic["status"])
    # Owner context is assembled for downstream consumers (goals/coding) and
    # recorded as metadata; it never overrides system policy.
    from synapse.api.personal_context import PersonalContextManager

    context_manager = PersonalContextManager(store)
    personal_ctx = context_manager.build_context(
        principal=request.principal,
        workspace_root=str(workspace_root),
        active_project_id=project_id,
    )
    personal_assembly = context_manager.assemble(
        personal_ctx, query=summary.text[:300], token_budget=400
    )

    memory_id = _project_stable_id("pmem", owner, snapshot.digest)
    goal_id = _project_stable_id("goal", owner, snapshot.digest)
    if store.get_personal_memory(memory_id, owner) is None:
        memory_result = await service.invoke(
            NestedRequest(
                principal=request.principal,
                action_type="personal",
                action_name="memory_create",
                params={
                    "memory_id": memory_id,
                    "owner_id": owner,
                    "tenant_id": request.principal.tenant_id,
                    "workspace_id": str(workspace_root),
                    "memory_type": "project",
                    "content": summary.text,
                    "provenance": "tool_observed",
                    "source_identity": "project/analyze",
                    "source_context": {
                        "target_dir": summary.root,
                        "digest": snapshot.digest,
                        "project_id": project_id,
                        "workspace_path": snapshot.workspace_path,
                        "recipe_version": ANALYSIS_RECIPE_VERSION,
                        "completeness": summary.completeness,
                        "file_count": summary.file_count,
                        "issue_count": len(summary.issues),
                        "previous_analysis_id": (previous["analysis_id"] if previous else None),
                        "changed_files": changes,
                        "analysis_confidence": summary.analysis_confidence,
                        "observations": [item.__dict__ for item in summary.observations],
                    },
                    "confidence": summary.analysis_confidence,
                    "verification_status": "verified_inventory",
                    "visibility": "private",
                    "retention_policy": "workspace",
                },
                idempotency_key=f"project:{analysis_id}:memory",
                task_id=request.task_id,
                trace_id=request.trace_id,
            )
        )
        if not memory_result.success:
            store.update_project_analysis(
                analysis_id,
                {"status": "memory_failed", "error": memory_result.error, "memory_id": memory_id},
                "memory_failed",
            )
            return {
                "success": False,
                "status": "reconciliation_required",
                "failed_step": "memory",
                "error": memory_result.error,
                "analysis_id": analysis_id,
                "protocol_version": PROTOCOL_VERSION,
            }
        store.update_project_analysis(
            analysis_id,
            {
                "status": "goal_pending",
                "memory_id": memory_id,
                "memory_invocation_id": memory_result.invocation_id,
            },
            "memory_written",
        )
    else:
        memory_result = None

    if store.get_personal_goal(goal_id, owner) is None:
        milestones = [{**item, "analysis_id": analysis_id} for item in summary.milestones()]
        goal_result = await service.invoke(
            NestedRequest(
                principal=request.principal,
                action_type="personal",
                action_name="goal_create",
                params={
                    "goal_id": goal_id,
                    "owner_id": owner,
                    "description": str(
                        params.get("description")
                        or f"Развить проект {Path(summary.root).name}: investigation {snapshot.digest[:12]}"
                    ),
                    "desired_outcome": str(
                        params.get("desired_outcome")
                        or "Подтвердить вводные и реализовать приоритетный план улучшений"
                    ),
                    "acceptance_criteria": [
                        "Каждый milestone имеет receipt с подтверждённым результатом",
                        "Завершение требует evidence, а не только ответа модели",
                    ],
                    "constraints": [f"Доступ только к каталогу {summary.root}"],
                    "milestones": milestones,
                    "priority": str(params.get("priority", "medium")),
                    "dependency_graph": {},
                    "budget_usd": 0,
                },
                idempotency_key=f"project:{analysis_id}:goal",
                task_id=request.task_id,
                trace_id=request.trace_id,
            )
        )
        if not goal_result.success:
            store.update_project_analysis(
                analysis_id,
                {"status": "goal_failed", "error": goal_result.error, "goal_id": goal_id},
                "goal_failed",
            )
            return {
                "success": False,
                "status": "reconciliation_required",
                "failed_step": "goal",
                "error": goal_result.error,
                "analysis_id": analysis_id,
                "memory_id": memory_id,
                "protocol_version": PROTOCOL_VERSION,
            }
        store.update_project_analysis(
            analysis_id,
            {
                "status": "goal_written",
                "goal_id": goal_id,
                "goal_invocation_id": goal_result.invocation_id,
            },
            "goal_written",
        )
    else:
        goal_result = None

    result = {
        "success": True,
        "status": "success",
        "analysis_id": analysis_id,
        "project_id": project_id,
        "snapshot_digest": snapshot.digest,
        "summary": summary.to_dict(),
        "semantic": semantic,
        "changed_files": changes,
        "personal_context": {
            "owner_id": personal_ctx.owner_id,
            "selected_memory_ids": list(personal_assembly.selected_ids),
            "used_tokens": personal_assembly.used_tokens,
            "policy_revision": personal_assembly.policy_revision,
        },
        "previous_analysis_id": previous["analysis_id"] if previous else None,
        "memory": {
            "memory_id": memory_id,
            "success": True,
            "invocation_id": (
                memory_result.invocation_id
                if memory_result
                else (existing or {}).get("memory_invocation_id")
            ),
        },
        "goal": {
            "goal_id": goal_id,
            "success": True,
            "invocation_id": (
                goal_result.invocation_id
                if goal_result
                else (existing or {}).get("goal_invocation_id")
            ),
        },
        "duplicate": False,
        "protocol_version": PROTOCOL_VERSION,
    }
    store.update_project_analysis(
        analysis_id,
        {"status": "complete", "result": result, "error": None},
        "analysis_completed",
    )
    return result


async def _project_analysis_list(
    request: InvocationRequest, service: Any | None = None
) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "personal store is unavailable"}
    target = request.params.get("target_dir")
    analyses = store.list_project_analyses(_owner_id(request), str(target) if target else None)
    return {
        "success": True,
        "analyses": [
            {
                "analysis_id": item["analysis_id"],
                "target_dir": item["target_dir"],
                "snapshot_digest": item["snapshot_digest"],
                "status": item["status"],
                "memory_id": item["memory_id"],
                "goal_id": item["goal_id"],
                "created_at": item["created_at"],
                "updated_at": item["updated_at"],
                "error": item["error"],
                "summary": (item.get("result") or {}).get("summary"),
                "semantic_status": ((item.get("result") or {}).get("semantic") or {}).get(
                    "status", "not_requested"
                ),
            }
            for item in analyses
        ],
        "protocol_version": PROTOCOL_VERSION,
    }


async def _project_milestone(
    request: InvocationRequest, service: Any | None = None
) -> dict[str, Any]:
    """Perform one verifiable project milestone from a durable analysis."""
    from synapse.api.project_analysis import ProjectAnalysisDenied, analyze_with_snapshot
    from synapse.core.invocation import InvocationStatus

    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "personal store is unavailable"}
    analysis = store.get_project_analysis(str(request.params.get("analysis_id", "")))
    if analysis is None or analysis["owner_id"] != _owner_id(request):
        return {"success": False, "status": "denied", "error": "analysis not found for owner"}
    kind = str(request.params.get("kind", ""))
    allowed = {"structure", "entry_points", "tests", "sources", "issues", "plan"}
    if kind not in allowed:
        return {
            "success": False,
            "status": "denied",
            "error": f"unsupported milestone kind: {kind}",
        }
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    target = Path(analysis["target_dir"])
    try:
        summary, snapshot = analyze_with_snapshot(
            target,
            workspace_root,
            project_id=analysis.get("project_id"),
        )
    except ProjectAnalysisDenied as exc:
        return {"success": False, "status": "denied", "error": str(exc)}
    if snapshot.digest != analysis["snapshot_digest"]:
        return {
            "success": False,
            "status": "snapshot_changed",
            "error": "project changed since analysis; re-run project/analyze",
        }
    evidence: dict[str, Any]
    if kind == "structure":
        evidence = {
            "files": summary.files,
            "directories": summary.directory_count,
            "key_files": summary.key_files,
            "build_system": summary.build_system,
        }
    elif kind == "entry_points":
        evidence = {"entry_points": summary.entry_points}
    elif kind == "tests":
        evidence = {"test_files": summary.test_files}
    elif kind == "sources":
        evidence = {
            "modules": summary.modules,
            "import_edges": summary.import_edges,
            "observations": [item.__dict__ for item in summary.observations],
        }
    elif kind == "issues":
        evidence = {"issues": [item.__dict__ for item in summary.issues]}
    else:
        result = analysis.get("result") or {}
        semantic = result.get("semantic") or {}
        evidence = {
            "semantic_status": semantic.get("status", "model_unavailable"),
            "prioritized_plan": (
                semantic.get("review", {}).get("prioritized_plan")
                if semantic.get("status") == "semantic"
                else [item["detail"] for item in summary.issues]
            ),
            "grounded_issues": [item.__dict__ for item in summary.issues],
        }
    return {
        "success": True,
        "status": "verified",
        "kind": kind,
        "snapshot_digest": snapshot.digest,
        "analysis_id": analysis["analysis_id"],
        "evidence": evidence,
        "verification": {
            "decision": "confirmed_by_snapshot",
            "source": "project/milestone",
            "status": InvocationStatus.SUCCESS.value,
        },
        "protocol_version": PROTOCOL_VERSION,
    }


async def _computer_inspect(request: InvocationRequest) -> dict[str, Any]:
    import hashlib
    import json
    import os
    import platform
    import time

    payload = {
        "os_family": platform.system().lower(),
        "python_version": platform.python_version(),
        "cpu_count": os.cpu_count() or 1,
        "runtime_status": "available",
        "uptime_seconds": round(time.monotonic(), 3),
        "workspace_configured": bool(request.principal.workspace_root),
        "protocol_version": PROTOCOL_VERSION,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "success": True,
        "result": payload,
        "evidence": {
            "result_digest": digest,
            "source": "local_computer_adapter",
            "environment_exposed": False,
            "filesystem_read": False,
            "processes_enumerated": False,
        },
    }


async def _node_inspect(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    import os
    from datetime import UTC, datetime, timedelta

    from synapse.node.authority import NodeAuthorizationError

    authority = getattr(service, "node_authority", None)
    if authority is None:
        return {
            "success": False,
            "status": "unavailable",
            "error": "node runtime is not configured",
        }
    action_key = "node/system.inspect"
    capabilities = ("node:inspect",)
    try:
        node = authority.select_node(
            tenant_id=request.principal.tenant_id,
            required_capabilities=list(capabilities),
            deadline=request.deadline.isoformat() if request.deadline else "",
            affinity_node_id=request.params.get("node_id"),
        )
        delegated = authority.authorize_dispatch(
            principal_capabilities=request.principal.capabilities,
            tenant_id=request.principal.tenant_id,
            node=node,
            action_capabilities=capabilities,
            delegated_scope=capabilities,
        )
    except NodeAuthorizationError as exc:
        return {"success": False, "status": "denied", "error": str(exc)}

    deadline = request.deadline or datetime.now(UTC) + timedelta(seconds=30)
    from synapse.core.invocation import action_fingerprint

    dispatch = authority.store.create_dispatch(
        {
            "invocation_id": request.invocation_id,
            "task_id": request.task_id or request.invocation_id,
            "tenant_id": request.principal.tenant_id,
            "node_id": node["node_id"],
            "action_key": action_key,
            "params_fingerprint": action_fingerprint(action_key, "inspect", dict(request.params)),
            "delegated_capabilities": delegated,
            "deadline": deadline.isoformat(),
            "idempotency_key": request.idempotency_key or request.invocation_id,
            "trace_id": request.trace_id,
        },
        fencing_generation=1,
    )
    try:
        from synapse.llm.credentials.protocol import SecretError

        credential_store = getattr(service, "credential_store", None)
        if credential_store is None:
            raise SecretError("credential store is not configured")
        secret = await credential_store.resolve(f"secret://db/nodes/{node['node_id']}/receipt_key")
        token = authority.store.dispatch_token(secret.reveal(), dispatch)
        authority.store.set_dispatch_token(request.invocation_id, token)
        dispatch["delegated_token"] = token
    except Exception as exc:
        authority.store.complete_dispatch(
            request.invocation_id,
            status="interrupted",
            receipt={},
            result=None,
            reconciliation_state="delegation_token_unavailable",
        )
        return {
            "success": False,
            "status": "interrupted",
            "error": f"could not issue a scoped delegation token: {type(exc).__name__}",
        }
    try:
        while datetime.now(UTC) < deadline:
            current = authority.store.get_dispatch(request.invocation_id)
            if current and current["status"] in {"succeeded", "failed", "interrupted"}:
                receipt = current.get("receipt") or {}
                if current["status"] != "succeeded" or not receipt:
                    return {
                        "success": False,
                        "status": current["status"],
                        "error": (current.get("reconciliation_state") or "node did not verify"),
                    }
                try:
                    decision, observation = await authority.verify_receipt(
                        invocation_id=request.invocation_id,
                        node_id=node["node_id"],
                        tenant_id=request.principal.tenant_id,
                        receipt=receipt,
                        credential_store=getattr(service, "credential_store", None),
                    )
                except NodeAuthorizationError as exc:
                    return {"success": False, "status": "denied", "error": str(exc)}
                if decision.decision != "confirmed_success":
                    return {
                        "success": False,
                        "status": "interrupted",
                        "error": decision.reason,
                        "reconciliation": decision.decision,
                    }
                return {
                    "success": True,
                    "status": "success",
                    "node_id": node["node_id"],
                    "result": current.get("result"),
                    "evidence": dict(observation.observed_external_state),
                    "verification": {
                        "decision": decision.decision,
                        "status": observation.verification_status,
                        "confidence": observation.confidence,
                    },
                }
            await asyncio.sleep(0.05)
    except asyncio.CancelledError:
        # The invocation deadline fired while the remote action was in flight;
        # the external outcome is unknown and must never be reported as success.
        authority.store.complete_dispatch(
            request.invocation_id,
            status="interrupted",
            receipt={},
            result=None,
            reconciliation_state="timeout_before_receipt",
        )
        raise
    authority.store.complete_dispatch(
        request.invocation_id,
        status="interrupted",
        receipt={},
        result=None,
        reconciliation_state="timeout_before_receipt",
    )
    return {
        "success": False,
        "status": "interrupted",
        "error": "node dispatch timed out before a verified receipt",
    }


_EXTERNAL_AGENT_CAPABILITIES = frozenset(
    {
        "fs:read",
        "fs:write",
        "memory:read",
        "memory:write",
        "net:http",
        "code:generate",
        "os:process",
    }
)


def _delegated_capabilities(
    request: InvocationRequest,
) -> tuple[set[str] | None, set[str]]:
    """Intersection of principal grants, policy allow-list and explicit request."""
    requested = {str(item) for item in request.params.get("delegated_capabilities") or []}
    policy_allowed = set(request.principal.capabilities) & _EXTERNAL_AGENT_CAPABILITIES
    escalation = requested - policy_allowed
    if escalation:
        return None, escalation
    return requested, set()


def _get_agent_harness(agent_id: str):
    from synapse.harnesses import ClaudeCodeHarness, CodexHarness

    if agent_id == "codex":
        return CodexHarness()
    if agent_id == "claude_code":
        return ClaudeCodeHarness()
    raise KeyError(f"unknown agent: {agent_id}")


async def _agent_invoke(request: InvocationRequest) -> dict[str, Any]:
    from pathlib import Path

    from synapse.harnesses import HarnessRequest

    params = request.params
    agent_id = str(params.get("agent_id", ""))
    if agent_id not in {"codex", "claude_code"}:
        return {"success": False, "error": "agent not found"}
    delegated, escalation = _delegated_capabilities(request)
    if delegated is None:
        return {
            "success": False,
            "status": "denied",
            "error": f"delegation would escalate capabilities: {sorted(escalation)}",
        }
    if params.get("write_enabled") and "fs:write" not in delegated:
        return {
            "success": False,
            "status": "denied",
            "error": "write_enabled requires a delegated fs:write capability",
        }
    workspace = Path(str(params["workspace_root"])).expanduser().resolve()
    harness = _get_agent_harness(agent_id)
    harness_request = HarnessRequest(
        task_id=str(params.get("invocation_id") or request.invocation_id),
        run_id=str(params.get("invocation_id") or request.invocation_id),
        prompt=str(params.get("task", "")),
        workspace_id=str(workspace),
        metadata={
            "workspace_root": str(workspace),
            "workspace_scope": str(workspace),
            "delegated_capabilities": sorted(delegated),
            "verification_strategy": "harness_receipt",
            **({"model": params["model"]} if params.get("model") else {}),
        },
    )
    if params.get("timeout_seconds") is not None:
        harness.timeout_seconds = float(params["timeout_seconds"])
    result = await _maybe_await(harness.execute(harness_request))
    receipt = getattr(result, "receipt", {}) or {}
    if not getattr(result, "success", False):
        return {
            "success": False,
            "status": "failed",
            "error": getattr(result, "error", None) or "external agent failed",
            "receipt": receipt,
        }
    output = getattr(result, "output", None)
    if not isinstance(output, str) or not output.strip():
        return {
            "success": False,
            "status": "unverified",
            "error": "external agent returned no final output",
            "receipt": receipt,
        }
    if not (isinstance(receipt, dict) and receipt.get("verified") is True):
        return {
            "success": False,
            "status": "unverified",
            "error": "unverified external agent result has no verifiable receipt",
        }
    return {
        "success": True,
        "status": "success",
        "agent": agent_id,
        "output": output,
        "error": getattr(result, "error", None),
        "receipt": receipt,
        "delegated_capabilities": sorted(delegated),
    }


async def _agent_connect(request: InvocationRequest) -> dict[str, Any]:
    from synapse.integrations.external_agents import sync_agents_to_control_plane

    agent_id = str(request.params.get("agent_id", ""))
    if agent_id not in {"codex", "claude_code"}:
        return {"success": False, "status": "not_found", "error": "agent not found"}
    synced = await _maybe_await(sync_agents_to_control_plane())
    entry = next((item for item in synced if item["id"] == agent_id), None)
    if entry is None:
        return {
            "success": False,
            "error": "agent CLI was not found on this machine",
        }
    # A connection is not a task execution and never implies success of one.
    return {"success": True, "agent": entry, "connected": True, "task_executed": False}


async def _provider_create(request: InvocationRequest, credentials: Any = None) -> dict[str, Any]:
    from synapse.api.routes.providers import ProviderCreate, provider_service
    from synapse.config.settings import local_only_enabled

    params = request.params
    base_url = params.get("base_url")
    error = _validate_provider_endpoint(base_url, local_only_enabled())
    if error:
        return {"success": False, "error": error}
    secret, error = await _provider_secret(request, credentials, purpose="provider_create")
    if error:
        return {"success": False, "error": error}
    try:
        data = ProviderCreate(
            name=str(params["name"]),
            api_key=secret,
            credential_ref=params.get("credential_ref"),
            models=list(params.get("models") or []),
            priority=int(params.get("priority", 3)),
            base_url=base_url,
            api_mode=params.get("api_mode", "openai_compatible"),
            auth_type=params.get("auth_type", "api_key"),
            tenant_id=request.principal.tenant_id,
        )
        return {
            "success": True,
            "provider": await _maybe_await(provider_service.create_provider(data)),
        }
    except (KeyError, ValueError, HTTPException) as exc:
        return {"success": False, "error": str(exc)[:500]}


async def _provider_update(request: InvocationRequest, credentials: Any = None) -> dict[str, Any]:
    from synapse.api.routes.providers import ProviderUpdate, provider_service
    from synapse.config.settings import local_only_enabled

    params = request.params
    error = _validate_provider_endpoint(params.get("base_url"), local_only_enabled())
    if error:
        return {"success": False, "error": error}
    # A partial update that does not touch credentials may keep the existing
    # credential_ref; only a credential change demands a new secret.
    credential_change = (
        bool(getattr(request, "secret_handoff", None))
        or "credential_ref" in params
        or "auth_type" in params
    )
    secret, error = await _provider_secret(
        request, credentials, purpose="provider_update", require_secret=credential_change
    )
    if error:
        return {"success": False, "error": error}
    patch = {
        key: value
        for key, value in params.items()
        if key not in {"secret_token", "provider_id", "api_key_in_params"}
    }
    patch["tenant_id"] = request.principal.tenant_id
    if secret:
        patch["api_key"] = secret
    try:
        data = ProviderUpdate(**patch)
        provider = await _maybe_await(
            provider_service.update_provider(
                str(params["provider_id"]), data, tenant_id=request.principal.tenant_id
            )
        )
    except (ValueError, HTTPException) as exc:
        return {"success": False, "error": str(exc)[:500]}
    if provider is None:
        return {"success": False, "status": "not_found", "error": "Provider not found"}
    return {"success": True, "provider": provider}


async def _provider_delete(
    request: InvocationRequest, service: Any | None = None
) -> dict[str, Any]:
    from synapse.api.routes.providers import provider_service

    provider_id = str(request.params.get("provider_id", ""))
    manager = getattr(getattr(service, "omnirouter", None), "transport_manager", None)
    active = provider_service.active_requests(provider_id) + (
        manager.active_count(provider_id) if manager is not None else 0
    )
    if active:
        return {
            "success": False,
            "error": f"Provider {provider_id} has {active} in-flight request(s)",
        }
    deleted = await _maybe_await(
        provider_service.delete_provider(provider_id, tenant_id=request.principal.tenant_id)
    )
    if not deleted:
        return {"success": False, "status": "not_found", "error": "Provider not found"}
    if manager is not None:
        manager.retire(provider_id)
    return {"success": True, "deleted": True, "provider_id": provider_id}


async def _provider_priority(request: InvocationRequest) -> dict[str, Any]:
    from synapse.api.routes.providers import provider_service

    provider = await _maybe_await(
        provider_service.set_priority(
            str(request.params.get("provider_id", "")),
            int(request.params.get("priority", 3)),
            tenant_id=request.principal.tenant_id,
        )
    )
    if provider is None:
        return {"success": False, "status": "not_found", "error": "Provider not found"}
    return {"success": True, "provider": provider}


async def _provider_test(request: InvocationRequest) -> dict[str, Any]:
    from synapse.api.routes.providers import provider_service

    result = await _maybe_await(
        provider_service.test_connection(
            str(request.params.get("provider_id", "")),
            tenant_id=request.principal.tenant_id,
        )
    )
    # The invocation succeeded even when the probe itself reports failure; the
    # probe payload is data, not a failure of the governed action.
    return {"success": True, "status": "success", "result": result}


async def _routing_update_policy(request: InvocationRequest) -> dict[str, Any]:
    from synapse.api.routes.runtime_config import save_runtime_config_values
    from synapse.config.settings import local_only_enabled
    from synapse.llm.omnirouter import LOCAL_PROVIDERS

    values = request.params.get("values") or {}
    if not isinstance(values, dict):
        return {"success": False, "error": "values must be an object"}
    if local_only_enabled():
        fallback = str(values.get("fallback_order", "")).lower()
        for provider in LOCAL_PROVIDERS:
            fallback = fallback.replace(provider, "")
        if any(name in fallback for name in ("anthropic", "openai", "gemini", "deepseek", "codex")):
            return {
                "success": False,
                "error": "local-only policy forbids a cloud provider in fallback_order",
            }
    revision, current = save_runtime_config_values(values)
    return {"success": True, "revision": revision, "values": current}


def _replica_directory() -> Path:
    from pathlib import Path

    configured = os.getenv("SYNAPSE_REPLICA_DIR")
    return (
        Path(configured).expanduser().resolve()
        if configured
        else Path.home() / ".synapse" / "replicas"
    )


def _replica_bundle_path(raw: str) -> tuple[Path | None, str | None]:
    from pathlib import Path

    if not raw:
        return None, "bundle path is required"
    candidate = Path(raw).expanduser().resolve()
    if not candidate.is_relative_to(_replica_directory()):
        return None, "bundle must live inside the configured replica directory"
    if candidate.suffix != ".zip" or not candidate.is_file():
        return None, "bundle not found"
    return candidate, None


async def _replica_import(request: InvocationRequest) -> dict[str, Any]:
    from synapse.replication import ReplicaBundleError, import_bundle

    candidate, error = _replica_bundle_path(str(request.params.get("path", "")))
    if error or candidate is None:
        return {"success": False, "error": error or "invalid bundle path"}
    try:
        result = import_bundle(
            candidate,
            root=request.principal.workspace_root,
            overwrite=bool(request.params.get("overwrite", False)),
        )
    except (ReplicaBundleError, OSError) as exc:
        return {"success": False, "error": str(exc)[:500]}
    return {"success": True, "result": result}


async def _training_start(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    import os

    from synapse.api.routes.training import TrainingRequest, _workspace
    from synapse.observability.logger import audit
    from synapse.training.jobs import TrainingJobs
    from synapse.training.sandbox import create_contract, get_training_sandbox

    params = request.params
    try:
        data = TrainingRequest(**params)
    except Exception as exc:
        return {"success": False, "error": f"invalid training request: {exc}"}

    runner = getattr(service, "training_sandbox", None) or get_training_sandbox()
    if runner is None or not runner.available():
        audit(
            {
                "event": "training_sandbox_unavailable",
                "tenant_id": request.principal.tenant_id,
                "protocol_version": PROTOCOL_VERSION,
            }
        )
        return {
            "success": False,
            "status": "denied",
            "error": (
                "no real training sandbox is available on this host; unisolated "
                "training is refused"
            ),
        }
    workspace_root = (
        Path(_workspace()).resolve() if callable(_workspace) else request.principal.workspace_root
    )
    from synapse.training.locking import TrainingLock

    try:
        lock = TrainingLock(workspace_root / ".synapse" / "training.lock")
        acquired = lock.acquire()
    except Exception as exc:
        return {"success": False, "status": "denied", "error": f"training lock unavailable: {exc}"}
    if not acquired:
        from synapse.api.routes.training import _resolve_model, _snapshots
        from synapse.training.trainer import _sha256_tree

        try:
            base = Path(_resolve_model(data.model_id))
            base_hash = _sha256_tree(base) if base.is_dir() else ""
        except Exception:
            base, base_hash = Path(""), ""
        try:
            snapshot = _snapshots().load(data.snapshot_id)
            snapshot_id = getattr(snapshot, "snapshot_id", data.snapshot_id)
            snapshot_hash = getattr(snapshot, "manifest_hash", "")
        except Exception:
            snapshot_id, snapshot_hash = data.snapshot_id, ""
        return {
            "success": True,
            "status": "completed",
            "training": {
                "status": "blocked",
                "run_id": f"train_{request.invocation_id.replace('-', '')[:12]}",
                "base_model": str(base),
                "base_model_hash": base_hash,
                "snapshot_id": snapshot_id,
                "snapshot_manifest_hash": snapshot_hash,
                "mode": data.mode,
                "blockers": ["training_running_in_another_process"],
                "activated": False,
            },
        }
    contract = create_contract(
        job_id=request.invocation_id,
        tenant_id=request.principal.tenant_id,
        workspace_id=str(workspace_root),
        artifact_identity=data.snapshot_id,
        runtime_image=os.getenv("SYNAPSE_TRAINING_SANDBOX_IMAGE", ""),
        entrypoint="synapse.training.sandbox_entry",
        deadline_seconds=(
            int(data.timeout_seconds) if getattr(data, "timeout_seconds", None) else 600
        ),
        workspace_root=workspace_root,
    )

    def evidence_for(outcome, run_id=None):
        return {
            "status": outcome.status,
            "run_id": run_id,
            "execution_id": contract.execution_id,
            "backend": outcome.evidence.get("backend"),
            "production_isolation": outcome.evidence.get("production_isolation", True),
            "artifacts": outcome.artifacts,
            "artifact_verified": outcome.artifacts_verified,
            "activated": False,
            "error": outcome.error,
        }

    if params.get("mode_job") is True:
        lock.release()
        jobs = TrainingJobs(workspace_root)
        audit(
            {
                "event": "training_job_admission_check",
                "workspace": str(workspace_root),
                "active": sorted(_ACTIVE_JOB_WORKSPACES),
                "jobs": [(item.get("run_id"), item.get("status")) for item in jobs.list(limit=50)],
                "protocol_version": PROTOCOL_VERSION,
            }
        )
        if str(workspace_root) in _ACTIVE_JOB_WORKSPACES or any(
            item.get("status") in {"queued", "running"} for item in jobs.list(limit=50)
        ):
            return {
                "success": False,
                "status": "conflict",
                "error": "A training job is already queued or running",
            }
        _ACTIVE_JOB_WORKSPACES.add(str(workspace_root))

        def sandbox_runner(run_id, cancel_event, progress):
            from dataclasses import replace

            import asyncio

            job_lock = TrainingLock(workspace_root / ".synapse" / "training.lock")
            if not job_lock.acquire():
                return {
                    "training": {
                        "status": "blocked",
                        "run_id": run_id,
                        "blockers": ["training_running_in_another_process"],
                    }
                }
            try:
                audit(
                    {
                        "event": "training_sandbox_job_started",
                        "run_id": run_id,
                        "has_cancel_event": cancel_event is not None,
                        "protocol_version": PROTOCOL_VERSION,
                    }
                )
                progress({"phase": "preparing"})
                job_contract = replace(contract, job_id=run_id, cancel_event=cancel_event)
                job_outcome = asyncio.run(runner.run(job_contract))
                progress({"phase": "verifying"})
                return {"training": evidence_for(job_outcome, run_id)}
            finally:
                job_lock.release()
                _ACTIVE_JOB_WORKSPACES.discard(str(workspace_root))

        job = jobs.submit(sandbox_runner, request=data.model_dump())
        return {"success": True, "job": job}

    try:
        outcome = await runner.run(contract)
        audit(
            {
                "event": "training_sandbox_finished",
                "tenant_id": request.principal.tenant_id,
                "execution_id": contract.execution_id,
                "backend": outcome.evidence.get("backend"),
                "status": outcome.status,
                "artifacts_verified": outcome.artifacts_verified,
                "protocol_version": PROTOCOL_VERSION,
            }
        )
        if not outcome.success or not outcome.artifacts_verified:
            return {
                "success": False,
                "status": outcome.status,
                "error": outcome.error or "sandbox result did not pass artifact verification",
                "evidence": outcome.evidence,
            }
        return {"success": True, "training": evidence_for(outcome)}
    finally:
        lock.release()


async def _training_cancel(request: InvocationRequest) -> dict[str, Any]:
    from synapse.api.routes.training import _cancel_training_job_impl

    try:
        result = await _cancel_training_job_impl(str(request.params.get("run_id", "")))
    except Exception as exc:
        return {"success": False, "status": "not_found", "error": str(exc)[:300]}
    if not result.get("cancelled"):
        return {
            "success": False,
            "error": result.get("reason") or "job could not be cancelled",
            **result,
        }
    return {"success": True, **result}


async def _adapter_activate(request: InvocationRequest) -> dict[str, Any]:
    from synapse.api.routes.training import (
        _adapter_payload,
        _clear_adapter_cache,
        _workspace,
    )
    from synapse.training.adapters import pin_adapter, unpin_adapter

    name = request.params.get("adapter_name")
    try:
        if name:
            payload = pin_adapter(_workspace(), str(name))
        else:
            unpin_adapter(_workspace())
            payload = {"pinned": None}
        _clear_adapter_cache()
        return {"success": True, **(_adapter_payload() | {"activation": payload})}
    except FileNotFoundError as exc:
        return {"success": False, "status": "not_found", "error": str(exc)[:300]}
    except ValueError as exc:
        return {"success": False, "status": "conflict", "error": str(exc)[:300]}
    except Exception as exc:
        return {"success": False, "error": str(exc)[:300]}


async def _dataset_snapshot(request: InvocationRequest) -> dict[str, Any]:
    from synapse.api.routes.training import SnapshotRequest, _create_snapshot_impl

    try:
        data = SnapshotRequest(**request.params)
        result = await _create_snapshot_impl(data)
    except Exception as exc:
        return {"success": False, "error": str(exc)[:300]}
    return {"success": True, **result}


async def _model_declare(request: InvocationRequest) -> dict[str, Any]:
    from synapse.models import ModelManifest, get_model_registry
    from synapse.models.secure_download import validate_source

    params = request.params
    model_id = str(params.get("model_id", "")).strip()
    source = str(params.get("source", "")).strip()
    if not model_id or ".." in model_id or ".." in source:
        return {"success": False, "error": "invalid model id or source"}
    error = validate_source(source)
    if error:
        return {"success": False, "error": error}
    manifest = ModelManifest(
        model_id=model_id,
        source=source,
        revision=str(params.get("revision", "main")),
        license=params.get("license"),
        tenant_id=request.principal.tenant_id,
        workspace_id=str(request.principal.workspace_root),
        status_detail="declared",
        verification={"source_validated": True},
    )
    get_model_registry().declare(manifest)
    return {"success": True, "model": manifest.model_dump()}


async def _model_download(request: InvocationRequest) -> dict[str, Any]:
    import asyncio
    import os
    import shutil
    from pathlib import Path

    from synapse.models import get_model_registry
    from synapse.models.secure_download import (
        artifact_digest,
        resolve_inside,
        validate_source,
    )

    registry = get_model_registry()
    model_id = str(request.params.get("model_id", ""))
    manifest = registry.get(model_id)
    if manifest is None:
        return {"success": False, "status": "not_found", "error": "Model is not declared"}
    error = validate_source(manifest.source)
    if error:
        return {"success": False, "error": error}

    try:
        max_bytes = int(os.getenv("SYNAPSE_MODEL_MAX_BYTES", "2000000000"))
        timeout = float(os.getenv("SYNAPSE_MODEL_DOWNLOAD_TIMEOUT", "300"))
    except ValueError:
        return {"success": False, "error": "invalid model download settings"}

    existing = (
        Path(manifest.local_path) if manifest.local_path else registry.find_local_artifact(model_id)
    )
    if existing is not None and existing.exists():
        safe = resolve_inside(registry.root, existing)
        digest = artifact_digest(safe, max_bytes=max_bytes) if safe else None
        if digest and digest[0] == manifest.artifact_hash:
            return {"success": True, "model": manifest.model_dump(), "duplicate": True}

    created_path = None
    try:
        updated = await asyncio.wait_for(
            asyncio.to_thread(registry.download, model_id), timeout=timeout
        )
        path = Path(updated.local_path or "")
        created_path = resolve_inside(registry.root, path)
        if created_path is None:
            raise ValueError("artifact path escapes the model directory")
        digest = artifact_digest(created_path, max_bytes=max_bytes)
        if digest is None:
            raise ValueError("artifact exceeds the size limit or cannot be read")
        if manifest.artifact_hash and digest[0] != manifest.artifact_hash:
            raise ValueError("artifact checksum mismatch")
    except (Exception, asyncio.CancelledError) as exc:
        if created_path is not None and created_path.exists():
            shutil.rmtree(created_path, ignore_errors=True)
        return {
            "success": False,
            "error": f"model download failed: {type(exc).__name__}: {str(exc)[:300]}",
        }

    verified = registry.declare(
        manifest.model_copy(
            update={
                "local_path": str(created_path),
                "status": "downloaded",
                "status_detail": "artifact_verified",
                "artifact_hash": digest[0],
                "artifact_size": digest[1],
                "verification": {
                    "source_validated": True,
                    "checksum_verified": True,
                    "path_confined": True,
                    "sha256": digest[0],
                },
            }
        )
    )
    return {"success": True, "model": verified.model_dump()}


async def _model_activate(request: InvocationRequest) -> dict[str, Any]:
    from datetime import UTC, datetime

    from synapse.models import get_model_registry

    registry = get_model_registry()
    manifest = registry.get(str(request.params.get("model_id", "")))
    if manifest is None:
        return {"success": False, "status": "not_found", "error": "Model is not declared"}
    if manifest.status != "downloaded" or not manifest.artifact_hash:
        return {
            "success": False,
            "status": "denied",
            "error": "model must be downloaded and checksum-verified before activation",
        }
    if not manifest.verification.get("checksum_verified"):
        return {
            "success": False,
            "status": "denied",
            "error": "model has no verification evidence",
        }
    activated = registry.declare(
        manifest.model_copy(
            update={
                "status": "active",
                "status_detail": "activated",
                "verification": {
                    **manifest.verification,
                    "activated_at": datetime.now(UTC).isoformat(),
                },
            }
        )
    )
    return {"success": True, "model": activated.model_dump()}


async def _model_delete(request: InvocationRequest) -> dict[str, Any]:
    import shutil
    from pathlib import Path

    from synapse.models import get_model_registry
    from synapse.models.secure_download import resolve_inside

    registry = get_model_registry()
    model_id = str(request.params.get("model_id", ""))
    manifest = registry.get(model_id)
    if manifest is None:
        return {"success": False, "status": "not_found", "error": "Model is not declared"}
    if manifest.local_path:
        safe = resolve_inside(registry.root, Path(manifest.local_path))
        if safe is None:
            return {"success": False, "error": "artifact path escapes the model directory"}
        if safe.exists() and safe.is_dir():
            shutil.rmtree(safe, ignore_errors=False)
    removed = registry.delete(model_id)
    if not removed:
        return {"success": False, "error": "model registry entry could not be removed"}
    return {"success": True, "deleted": True, "model_id": model_id}


async def _replica_export(request: InvocationRequest) -> dict[str, Any]:
    from synapse.replication import ReplicaBundleError, export_bundle

    directory = _replica_directory()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"replica_{uuid4().hex}.zip"
    try:
        manifest = export_bundle(target, root=request.principal.workspace_root)
    except (ReplicaBundleError, OSError) as exc:
        return {"success": False, "error": str(exc)[:500]}
    return {"success": True, "bundle": manifest, "path": str(target)}


def _agent_action(controller: Any, operation: str) -> Any:
    """Build a bound handler; the controller is owned by the runtime container."""

    async def handler(request: InvocationRequest) -> dict[str, Any]:
        if controller is None:
            return {"success": False, "error": "Agent lifecycle controller is unavailable"}
        agent_id = str(request.params.get("agent_id", ""))
        if operation == "start":
            return controller.start(agent_id)
        if operation == "stop":
            return controller.stop(agent_id)
        if operation == "update_config":
            config = request.params.get("config") or {}
            if not isinstance(config, dict):
                return {"success": False, "error": "config must be an object"}
            return controller.update_config(agent_id, config)
        return {"success": False, "error": f"Unknown agent operation: {operation}"}

    return handler


def _memory_owner(request: InvocationRequest) -> tuple[str, str]:
    """Server-resolved ownership: clients cannot choose tenant or workspace."""
    return request.principal.tenant_id, str(request.principal.workspace_root)


async def _memory_create(request: InvocationRequest) -> dict[str, Any]:
    from synapse.memory.vault import MemoryType, get_memory_vault

    params = request.params
    title, content = str(params.get("title", "")).strip(), str(params.get("content", "")).strip()
    if not title or not content:
        return {"success": False, "error": "title and content are required"}
    try:
        memory_type = MemoryType(str(params.get("memory_type", "project")))
    except ValueError:
        return {"success": False, "error": "unknown memory_type"}
    tenant_id, workspace_id = _memory_owner(request)
    try:
        entry = get_memory_vault().create_entry(
            title=title,
            content=content,
            memory_type=memory_type,
            tags=list(params.get("tags") or []),
            tenant_id=tenant_id,
            workspace_id=workspace_id,
        )
    except OSError as exc:
        return {"success": False, "error": f"memory storage failed: {exc}"}
    return {"success": True, "created": entry.to_dict()}


async def _memory_delete(request: InvocationRequest) -> dict[str, Any]:
    from synapse.memory.vault import get_memory_vault

    entry_id = str(request.params.get("entry_id", ""))
    if not entry_id:
        return {"success": False, "error": "entry_id is required"}
    tenant_id, workspace_id = _memory_owner(request)
    vault = get_memory_vault()
    if vault.get_entry(entry_id, tenant_id, workspace_id) is None:
        return {
            "success": False,
            "status": "not_found",
            "error": "Memory note not found for this tenant/workspace",
        }
    try:
        deleted = vault.delete_entry(entry_id, tenant_id, workspace_id)
    except OSError as exc:
        return {"success": False, "error": f"memory storage failed: {exc}"}
    if not deleted:
        return {"success": False, "error": "Memory note could not be deleted"}
    return {"success": True, "deleted": True, "id": entry_id}


def _patch_apply(request: InvocationRequest, service: Any | None = None) -> dict[str, Any]:
    from synapse.integrations.codex_engine import get_codex_engine

    patches_data = request.params.get("patches") or []
    task_id = str(request.params.get("coding_task_id") or "")
    if task_id:
        # Coding-originated patches must never overwrite user-owned Git state.
        from synapse.api.git_safety import (
            GitSafetyError,
            assess_patch_targets,
            inspect_workspace,
        )

        try:
            root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
            state = inspect_workspace(root)
            decision = assess_patch_targets(
                state,
                [str(item.get("file_path", "")) for item in patches_data],
                allow_dirty=bool(request.params.get("allow_dirty_worktree", False)),
            )
        except GitSafetyError as exc:
            return {"success": False, "status": "denied", "error": str(exc)}
        if decision["status"] != "allowed":
            return {
                "success": False,
                "status": decision["status"],
                "error": decision["reason"],
                "git_safety": decision,
            }
        transfer_id = str(request.params.get("transfer_id") or "")
        if transfer_id:
            from synapse.api.coding_workspace import (
                DisposableWorkspace,
                WorkspaceTransferError,
                verify_transfer,
            )

            transfer_store = getattr(getattr(service, "approvals", None), "store", None)
            transfer_task = transfer_store.get_coding_task(task_id) if transfer_store else None
            artifact = (transfer_task or {}).get("artifact") or {}
            transfer = (artifact.get("transfers") or {}).get(transfer_id)
            disposable_payload = artifact.get("disposable_workspace")
            if not transfer or not disposable_payload:
                return {"success": False, "status": "denied", "error": "unknown transfer id"}
            try:
                _disposable = DisposableWorkspace.from_dict(disposable_payload)
                verification = verify_transfer(
                    disposable=_disposable,
                    live_source=Path(_disposable.source),
                    target_paths=[item["path"] for item in transfer["patches"]],
                )
            except WorkspaceTransferError as exc:
                return {"success": False, "status": "denied", "error": str(exc)}
            if verification["status"] != "allowed":
                return {
                    "success": False,
                    "status": "conflict",
                    "error": "live files changed since transfer validation",
                    "transfer_verification": verification,
                }
            # The applied content must be exactly the transfer plan, not a new patch.
            expected = {item["path"]: item["updated_content"] for item in transfer["patches"]}
            actual = {
                str(item.get("file_path")): str(item.get("updated_content"))
                for item in patches_data
            }
            if actual != expected:
                return {
                    "success": False,
                    "status": "denied",
                    "error": "patch differs from the approved transfer plan",
                }

    engine = get_codex_engine()
    patch_objs = [
        engine.create_patch(item["file_path"], item["updated_content"]) for item in patches_data
    ]
    return engine.apply_patches_atomically(patch_objs)


def _orchestrator(request: InvocationRequest) -> dict[str, Any]:
    # The per-task handler is passed explicitly by the API; this placeholder
    # exists only so the manifest is registered before the first task.
    return {"success": False, "status": "unavailable", "error": "No orchestrator bound"}


# ----------------------------------------------------------------------
# Coding harness handlers (all writes go through nested gate invocations)
# ----------------------------------------------------------------------
def _coding_task_id(owner: str, analysis_id: str) -> str:
    token = hashlib.sha256(f"{owner}|{analysis_id}".encode("utf-8")).hexdigest()[:24]
    return f"code_{token}"


async def _code_plan_fix(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.api.coding import CodingContractError, build_issue, detect_fix_candidates
    from synapse.core.invocation import InvocationRequest as NestedRequest

    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "store unavailable"}
    analysis = store.get_project_analysis(str(request.params.get("analysis_id", "")))
    if analysis is None or analysis["owner_id"] != _owner_id(request):
        return {"success": False, "status": "denied", "error": "analysis not found for owner"}
    if analysis["status"] != "complete":
        return {"success": False, "status": "conflict", "error": "analysis is not complete"}
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    target = Path(analysis["target_dir"])
    try:
        candidates = detect_fix_candidates(target, workspace_root)
    except (OSError, ValueError) as exc:
        return {"success": False, "status": "denied", "error": str(exc)}
    if not candidates:
        return {
            "success": True,
            "status": "no_grounded_issue",
            "issues": [],
            "note": "No verifiable source-grounded issue was detected; no fix was proposed.",
        }
    issues = [
        build_issue(
            project_id=str(analysis.get("project_id") or ""),
            analysis_id=analysis["analysis_id"],
            snapshot_digest=analysis["snapshot_digest"],
            candidate=item,
        )
        for item in candidates
    ]
    owner = _owner_id(request)
    task_id = _coding_task_id(owner, analysis["analysis_id"])
    goal_id = f"goal_{hashlib.sha256(f'{owner}|{task_id}|fix'.encode()).hexdigest()[:24]}"
    milestones = [
        {
            "id": "plan",
            "action": "code/status",
            "task_id": task_id,
            "stage": "planned",
            "title": "Зафиксировать проблему",
            "depends_on": [],
        },
        {
            "id": "proposed",
            "action": "code/status",
            "task_id": task_id,
            "stage": "proposed",
            "title": "Проверить patch proposal",
            "depends_on": ["plan"],
        },
        {
            "id": "applied",
            "action": "code/status",
            "task_id": task_id,
            "stage": "applied",
            "title": "Подтвердить применение patch",
            "depends_on": ["proposed"],
        },
        {
            "id": "tested",
            "action": "code/status",
            "task_id": task_id,
            "stage": "tested",
            "title": "Подтвердить выполнение тестов",
            "depends_on": ["applied"],
        },
        {
            "id": "verified",
            "action": "code/status",
            "task_id": task_id,
            "stage": "verified",
            "title": "Подтвердить исправление",
            "depends_on": ["applied"],
        },
    ]
    goal_result = await service.invoke(
        NestedRequest(
            principal=request.principal,
            action_type="personal",
            action_name="goal_create",
            params={
                "goal_id": goal_id,
                "owner_id": owner,
                "description": f"Исправить проблему в проекте {analysis['target_dir']}",
                "desired_outcome": "Проблема исправлена и подтверждена разрешёнными проверками",
                "acceptance_criteria": [
                    "Patch применён через patch/apply_batch",
                    "Тесты выполнены через разрешённый runner или динамическая проверка помечена недоступной",
                    "Исправление подтверждено через code/verify_fix",
                ],
                "milestones": milestones,
                "dependency_graph": {},
                "priority": "medium",
                "budget_usd": 0,
            },
            idempotency_key=f"code:{task_id}:goal",
            task_id=request.task_id,
            trace_id=request.trace_id,
        )
    )
    if not goal_result.success:
        return {
            "success": False,
            "status": goal_result.status.value,
            "error": goal_result.error,
            "task_id": task_id,
        }
    store.create_coding_task(
        {
            "task_id": task_id,
            "owner_id": owner,
            "tenant_id": request.principal.tenant_id,
            "project_id": str(analysis.get("project_id") or ""),
            "analysis_id": analysis["analysis_id"],
            "issue_id": issues[0].issue_id,
            "stage": "planned",
            "artifact": {"issues": [item.to_dict() for item in issues], "goal_id": goal_id},
        }
    )
    return {
        "success": True,
        "status": "planned",
        "task_id": task_id,
        "goal_id": goal_id,
        "issues": [item.to_dict() for item in issues],
        "protocol_version": PROTOCOL_VERSION,
    }


async def _code_resume(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    """Continue one approved coding action with its original immutable params."""
    from synapse.core.invocation import (
        ApprovalReference,
        InvocationRequest as NestedRequest,
        action_fingerprint,
    )

    store = _personal_store(service)
    task = store.get_coding_task(str(request.params.get("task_id", ""))) if store else None
    if task is None or task["owner_id"] != _owner_id(request):
        return {"success": False, "status": "denied", "error": "coding task not found for owner"}
    action = str(request.params.get("requested_action", "run_tests"))
    if action != "run_tests":
        return {
            "success": False,
            "status": "denied",
            "error": f"unsupported resume action: {action}",
        }
    approval_id = str(request.params.get("approval_id") or "")
    if not approval_id:
        return {"success": False, "status": "denied", "error": "approval_id is required"}
    params = {
        "task_id": task["task_id"],
        "mode": "trusted_local",
        "trusted_local": True,
        "timeout_seconds": 60,
    }
    fingerprint = action_fingerprint("code", "run_tests", params)
    result = await service.invoke(
        NestedRequest(
            principal=request.principal,
            action_type="code",
            action_name="run_tests",
            params=params,
            approval=ApprovalReference(approval_id=approval_id, fingerprint=fingerprint),
            idempotency_key=f"code-resume:{task['task_id']}:{fingerprint}",
            task_id=task["task_id"],
            trace_id=request.trace_id,
        )
    )
    # The resume itself succeeded; the continued action's real outcome is
    # reported in `result`, including an honest failed test run.
    return {
        "success": True,
        "status": "resumed",
        "continued_status": result.status.value,
        "continued_receipt": dict(result.receipt),
        "result": result.result,
        "error": result.error,
        "invocation_receipt": dict(result.receipt),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _code_prepare_transfer(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    """Verify live preimages and freeze an exact transfer plan."""
    import uuid

    from synapse.api.coding_workspace import (
        DisposableWorkspace,
        WorkspaceTransferError,
        verify_transfer,
    )

    store = _personal_store(service)
    task = store.get_coding_task(str(request.params.get("task_id", ""))) if store else None
    if task is None or task["owner_id"] != _owner_id(request):
        return {"success": False, "status": "denied", "error": "coding task not found for owner"}
    proposal = (task["artifact"] or {}).get("proposal")
    disposable_payload = (task["artifact"] or {}).get("disposable_workspace")
    if not proposal or not disposable_payload:
        return {
            "success": False,
            "status": "conflict",
            "error": "a disposable workspace and proposal are required for transfer",
        }
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    patches = [
        {"path": item["path"], "updated_content": item["updated_content"]}
        for item in proposal["changes"]
    ]
    try:
        verification = verify_transfer(
            disposable=DisposableWorkspace.from_dict(disposable_payload),
            live_source=Path(DisposableWorkspace.from_dict(disposable_payload).source),
            target_paths=[item["path"] for item in patches],
        )
    except WorkspaceTransferError as exc:
        return {"success": False, "status": "denied", "error": str(exc)}
    if verification["status"] != "allowed":
        return {
            "success": False,
            "status": "conflict",
            "error": "live files changed since the disposable snapshot",
            "transfer_verification": verification,
        }
    transfer_id = f"tr_{uuid.uuid4().hex}"
    artifact = dict(task["artifact"])
    transfers = dict(artifact.get("transfers") or {})
    transfers[transfer_id] = {"patches": patches, "verification": verification}
    artifact["transfers"] = transfers
    store.update_coding_task(task["task_id"], {"artifact": artifact}, "transfer_prepared")
    return {
        "success": True,
        "status": "verified",
        "task_id": task["task_id"],
        "transfer_id": transfer_id,
        "patches": patches,
        "verification": verification,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _code_prepare_disposable(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    """Create a disposable copy for a dirty project, preserving user changes."""
    from synapse.api.coding_workspace import (
        WorkspaceTransferError,
        create_disposable_workspace,
    )
    from synapse.api.git_safety import GitSafetyError, inspect_workspace

    store = _personal_store(service)
    task = store.get_coding_task(str(request.params.get("task_id", ""))) if store else None
    if task is None or task["owner_id"] != _owner_id(request):
        return {"success": False, "status": "denied", "error": "coding task not found for owner"}
    analysis = store.get_project_analysis(task["analysis_id"])
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    source = Path(analysis["target_dir"])
    try:
        git_state = inspect_workspace(source)
        disposable = create_disposable_workspace(
            source=source,
            workspace_root=workspace_root,
            git_state=git_state,
            include_paths=tuple(request.params.get("include_paths") or ()),
        )
    except (WorkspaceTransferError, GitSafetyError, OSError, ValueError) as exc:
        return {"success": False, "status": "denied", "error": str(exc)[:300]}
    artifact = dict(task["artifact"])
    artifact["disposable_workspace"] = disposable.to_dict()
    store.update_coding_task(
        task["task_id"],
        {"stage": "disposable_prepared", "artifact": artifact},
        "disposable_workspace_created",
    )
    return {
        "success": True,
        "status": "prepared",
        "task_id": task["task_id"],
        "workspace_id": disposable.workspace_id,
        "path": disposable.path,
        "included_user_paths": list(disposable.included_user_paths),
        "git_state": disposable.git_state,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _code_propose_patch(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.api.coding import CodingContractError, build_proposal

    store = _personal_store(service)
    task = store.get_coding_task(str(request.params.get("task_id", ""))) if store else None
    if task is None or task["owner_id"] != _owner_id(request):
        return {"success": False, "status": "denied", "error": "coding task not found for owner"}
    if task["stage"] in {"proposed", "applied", "tested", "verified"}:
        return {
            "success": True,
            "status": "duplicate",
            "proposal": task["artifact"].get("proposal"),
            "task_id": task["task_id"],
        }
    analysis = store.get_project_analysis(task["analysis_id"])
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    target = Path(analysis["target_dir"])
    workspace_target = target
    disposable_payload = (task["artifact"] or {}).get("disposable_workspace")
    if disposable_payload:
        from synapse.api.coding_workspace import DisposableWorkspace

        target = Path(DisposableWorkspace.from_dict(disposable_payload).path)
    issue_payload = next(
        (
            item
            for item in task["artifact"].get("issues", [])
            if item["issue_id"] == task["issue_id"]
        ),
        None,
    )
    if issue_payload is None:
        return {"success": False, "status": "denied", "error": "issue not found in task"}
    from synapse.api.coding import CodingIssue

    issue = CodingIssue(**issue_payload)
    try:
        proposal = build_proposal(
            proposal_id=f"prop_{task['task_id']}",
            project_id=task["project_id"],
            analysis_id=task["analysis_id"],
            snapshot_digest=analysis["snapshot_digest"],
            issue=issue,
            target=target,
            workspace_root=workspace_root,
            workspace_target=workspace_target,
        )
    except CodingContractError as exc:
        return {"success": False, "status": "denied", "error": str(exc)}
    artifact = dict(task["artifact"])
    artifact["proposal"] = proposal.to_dict()
    store.update_coding_task(
        task["task_id"], {"stage": "proposed", "artifact": artifact}, "patch_proposed"
    )
    return {
        "success": True,
        "status": "proposed",
        "task_id": task["task_id"],
        "proposal": proposal.to_dict(),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _code_propose_model_patch(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    """Model-generated patch proposal with strict server-side validation."""
    from synapse.api.coding import (
        CodingContractError,
        CodingIssue,
        build_patch_prompt,
        parse_proposal,
        proposal_from_validated,
        safe_target,
    )
    from synapse.llm.gateway import RoutedLLM

    store = _personal_store(service)
    task = store.get_coding_task(str(request.params.get("task_id", ""))) if store else None
    if task is None or task["owner_id"] != _owner_id(request):
        return {"success": False, "status": "denied", "error": "coding task not found for owner"}
    router = getattr(service, "omnirouter", None)
    if router is None:
        return {
            "success": False,
            "status": "model_unavailable",
            "reason": "no_model_router_configured",
            "note": "Deterministic analysis only; no patch was generated.",
        }
    analysis = store.get_project_analysis(task["analysis_id"])
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    target = Path(analysis["target_dir"])
    issue_payload = next(
        (
            item
            for item in task["artifact"].get("issues", [])
            if item["issue_id"] == task["issue_id"]
        ),
        None,
    )
    if issue_payload is None:
        return {"success": False, "status": "denied", "error": "issue not found in task"}
    issue = CodingIssue(**issue_payload)
    excerpts: list[dict[str, str]] = []
    for source in issue.sources:
        path = safe_target(target, str(source["path"]))
        excerpts.append({"path": str(source["path"]), "content": path.read_text(encoding="utf-8")})
    prompt_revision = "patch-prompt-v1"
    prompt = build_patch_prompt(issue, excerpts)
    llm = RoutedLLM(router=router, purpose="coding_patch", local_only=True)
    try:
        response = await llm.generate(prompt)
    except Exception as exc:
        return {
            "success": False,
            "status": "model_unavailable",
            "reason": f"{type(exc).__name__}: {exc}"[:300],
            "note": "No patch was applied.",
        }
    try:
        data = parse_proposal(str(response.get("content", "")))
        proposal = proposal_from_validated(
            data,
            proposal_id=f"prop_model_{task['task_id']}",
            project_id=task["project_id"],
            analysis_id=task["analysis_id"],
            snapshot_digest=analysis["snapshot_digest"],
            issue_id=issue.issue_id,
            target=target,
            workspace_root=workspace_root,
            model=str(response.get("model") or ""),
            prompt_revision=prompt_revision,
        )
    except CodingContractError as exc:
        return {
            "success": False,
            "status": "invalid_proposal",
            "error": str(exc)[:300],
            "note": "No patch was applied.",
        }
    artifact = dict(task["artifact"])
    artifact["proposal"] = proposal.to_dict()
    store.update_coding_task(
        task["task_id"], {"stage": "proposed", "artifact": artifact}, "model_patch_proposed"
    )
    return {
        "success": True,
        "status": "proposed",
        "task_id": task["task_id"],
        "proposal": proposal.to_dict(),
        "model": response.get("model"),
        "provider": response.get("provider"),
        "prompt_revision": prompt_revision,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _code_run_tests(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    """Isolated execution when verified, otherwise explicit trusted-local only.

    There is deliberately no automatic fallback from isolated to trusted_local.
    """
    import uuid

    from synapse.api.coding import CodingContractError, run_trusted_tests
    from synapse.api.coding_sandbox import (
        CodingSandboxContract,
        CodingSandboxUnavailable,
        DockerCodingSandbox,
        prepare_snapshot,
    )

    store = _personal_store(service)
    task = store.get_coding_task(str(request.params.get("task_id", ""))) if store else None
    if task is None or task["owner_id"] != _owner_id(request):
        return {"success": False, "status": "denied", "error": "coding task not found for owner"}
    analysis = store.get_project_analysis(task["analysis_id"])
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    target = Path(analysis["target_dir"])
    mode = str(request.params.get("mode", "isolated"))
    if mode not in {"isolated", "trusted_local"}:
        return {
            "success": False,
            "status": "denied",
            "error": f"unsupported execution mode: {mode}",
        }

    evidence: dict[str, Any]
    if mode == "isolated":
        sandbox = getattr(service, "coding_sandbox", None) or DockerCodingSandbox()
        if not sandbox.available():
            return {
                "success": False,
                "status": "blocked",
                "reason": "isolated_backend_unavailable",
                "note": (
                    "No verified isolated backend. Trusted-local execution requires "
                    "a separate explicit request with mode=trusted_local."
                ),
            }
        execution_id = f"code-exec-{uuid.uuid4().hex}"
        try:
            snapshot = prepare_snapshot(
                source=target, workspace_root=workspace_root, execution_id=execution_id
            )
            output = workspace_root / ".synapse" / "coding-output" / execution_id
            output.mkdir(parents=True, exist_ok=True)
            contract = CodingSandboxContract(
                execution_id=execution_id,
                workspace_id=str(workspace_root),
                image=sandbox.image,
                command=("python", "-m", "pytest", "-q"),
                input_dir=str(snapshot),
                output_dir=str(output),
                deadline_seconds=int(request.params.get("timeout_seconds", 120)),
            )
            result = sandbox.run(contract)
        except (CodingSandboxUnavailable, OSError, ValueError) as exc:
            return {"success": False, "status": "blocked", "reason": str(exc)[:300]}
        evidence = {
            "status": result.status,
            "exit_code": result.exit_code,
            "output": result.output,
            "execution_mode": "isolated",
            "production_isolation": True,
            "artifacts": result.artifacts,
            "artifacts_verified": result.artifacts_verified,
            "evidence": result.evidence,
        }
    else:
        if not request.params.get("trusted_local", False):
            return {
                "success": False,
                "status": "blocked",
                "reason": "explicit_trusted_local_consent_required",
                "note": "No untrusted project code was executed on the host.",
            }
        try:
            evidence = run_trusted_tests(
                target=target,
                command=[os.sys.executable, "-m", "pytest", "-q"],
                timeout_seconds=float(request.params.get("timeout_seconds", 60)),
                workspace_root=workspace_root,
            )
        except CodingContractError as exc:
            return {"success": False, "status": "denied", "error": str(exc)}

    artifact = dict(task["artifact"])
    artifact["test_evidence"] = evidence
    store.update_coding_task(
        task["task_id"],
        {
            "stage": "tested" if evidence["status"] == "passed" else "test_failed",
            "artifact": artifact,
        },
        "tests_executed",
    )
    return {
        "success": evidence["status"] == "passed",
        "status": evidence["status"],
        "task_id": task["task_id"],
        "test_evidence": evidence,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _code_verify_fix(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    """Verify real file changes and record evidence; no claim without proof."""
    from synapse.api.coding import static_verify, verify_preimages
    from synapse.core.invocation import InvocationRequest as NestedRequest

    store = _personal_store(service)
    task = store.get_coding_task(str(request.params.get("task_id", ""))) if store else None
    if task is None or task["owner_id"] != _owner_id(request):
        return {"success": False, "status": "denied", "error": "coding task not found for owner"}
    proposal_payload = (task["artifact"] or {}).get("proposal")
    if not proposal_payload:
        return {"success": False, "status": "conflict", "error": "no patch proposal was prepared"}
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    from synapse.api.coding import PatchChange, PatchProposal

    proposal = PatchProposal(
        proposal_id=proposal_payload["proposal_id"],
        project_id=proposal_payload["project_id"],
        analysis_id=proposal_payload["analysis_id"],
        snapshot_digest=proposal_payload["snapshot_digest"],
        issue_id=proposal_payload["issue_id"],
        changes=[PatchChange(**item) for item in proposal_payload["changes"]],
        expected_effects=proposal_payload["expected_effects"],
        justification=proposal_payload["justification"],
        acceptance_criteria=proposal_payload["acceptance_criteria"],
        source=proposal_payload["source"],
    )
    fingerprint = proposal.to_dict()["fingerprint"]
    analysis = store.get_project_analysis(task["analysis_id"])
    target = Path(analysis["target_dir"])
    mismatches = verify_preimages(proposal, workspace_root)
    applied = all(
        (workspace_root / change.path).read_text(encoding="utf-8") == change.updated_content
        for change in proposal.changes
    )
    static = static_verify(target, workspace_root, [item.path for item in proposal.changes])
    test_evidence = (task["artifact"] or {}).get("test_evidence") or {}
    tested = test_evidence.get("status") == "passed"
    verified = bool(applied and static["status"] == "passed")
    stages = {
        "applied": applied,
        "tested": tested,
        "verified": verified,
        "preimage_matches": not mismatches,
    }
    artifact = dict(task["artifact"])
    artifact.update({"verification": stages, "static_check": static})
    owner = _owner_id(request)
    goal_id = artifact["goal_id"]
    goal_result = await service.invoke(
        NestedRequest(
            principal=request.principal,
            action_type="personal",
            action_name="goal_update",
            params={
                "goal_id": goal_id,
                "owner_id": owner,
                "status": "completed" if verified and tested else "in_progress",
                "progress": round(sum(stages.values()) / 3, 3),
                "evidence": [
                    {
                        "stage": "verify_fix",
                        "proposal_fingerprint": fingerprint,
                        "applied": applied,
                        "tested": tested,
                        "static": static,
                        "verification": "confirmed_by_filesystem" if applied else "unverified",
                    }
                ],
                "event": "coding_verification",
            },
            idempotency_key=f"code:{task['task_id']}:verify:{fingerprint}",
            task_id=request.task_id,
            trace_id=request.trace_id,
        )
    )
    memory_result = await service.invoke(
        NestedRequest(
            principal=request.principal,
            action_type="personal",
            action_name="memory_create",
            params={
                "memory_id": f"pmem_{hashlib.sha256(f'{owner}|{fingerprint}'.encode()).hexdigest()[:24]}",
                "owner_id": owner,
                "tenant_id": request.principal.tenant_id,
                "workspace_id": str(workspace_root),
                "memory_type": "procedural",
                "content": (
                    f"Проект {task['project_id']}: proposals {proposal.to_dict()['fingerprint'][:12]}. "
                    f"Applied={applied}, tested={tested}, static={static['status']}, verified={verified}."
                ),
                "provenance": "tool_observed",
                "source_identity": "code/verify_fix",
                "source_context": {
                    "task_id": task["task_id"],
                    "goal_id": goal_id,
                    "snapshot_digest": proposal.snapshot_digest,
                    "fingerprint": fingerprint,
                },
                "confidence": 0.95,
                "verification_status": "verified_inventory",
                "visibility": "private",
                "retention_policy": "workspace",
            },
            idempotency_key=f"code:{task['task_id']}:memory",
            task_id=request.task_id,
            trace_id=request.trace_id,
        )
    )
    store.update_coding_task(
        task["task_id"],
        {"stage": "verified" if verified and tested else "applied", "artifact": artifact},
        "fix_verified" if verified else "fix_unverified",
    )
    return {
        "success": bool(verified and tested and goal_result.success),
        "status": "verified" if verified and tested else "partial",
        "task_id": task["task_id"],
        "goal_id": goal_id,
        "stages": stages,
        "static_check": static,
        "test_status": test_evidence.get("status", "not_executed"),
        "goal_updated": goal_result.success,
        "memory_written": memory_result.success,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _code_status_list(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "store unavailable"}
    return {
        "success": True,
        "tasks": store.list_coding_tasks(
            _owner_id(request),
            str(request.params["project_id"]) if request.params.get("project_id") else None,
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _code_status(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    """Read-only milestone verifier for coding goals."""
    store = _personal_store(service)
    task = store.get_coding_task(str(request.params.get("task_id", ""))) if store else None
    if task is None or task["owner_id"] != _owner_id(request):
        return {"success": False, "status": "denied", "error": "coding task not found for owner"}
    expected = str(request.params.get("stage", ""))
    verification = (task["artifact"] or {}).get("verification") or {}
    stage_ok = {
        "planned": True,
        "proposed": bool((task["artifact"] or {}).get("proposal")),
        "applied": bool(verification.get("applied")),
        "tested": bool(verification.get("tested")),
        "verified": bool(verification.get("verified")),
    }
    return {
        "success": bool(stage_ok.get(expected)),
        "status": "verified" if stage_ok.get(expected) else "not_verified",
        "task_id": task["task_id"],
        "stage": expected,
        "stages": verification,
        "protocol_version": PROTOCOL_VERSION,
    }


# ----------------------------------------------------------------------
# Personal continual learning handlers
# ----------------------------------------------------------------------
def _personal_owner(request: InvocationRequest) -> str:
    return _owner_id(request)


async def _personal_context(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.api.personal_context import PersonalContextManager

    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "store unavailable"}
    manager = PersonalContextManager(store)
    context = manager.build_context(
        principal=request.principal,
        workspace_root=str(getattr(service, "workspace_root", Path.cwd())),
        active_project_id=request.params.get("active_project_id"),
        active_goal_id=request.params.get("active_goal_id"),
        selected_base_model=request.params.get("selected_base_model"),
        active_personal_adapter=request.params.get("active_personal_adapter"),
    )
    assembled = manager.assemble(
        context,
        query=str(request.params.get("query", "")),
        token_budget=int(request.params.get("token_budget", 1200)),
    )
    return {
        "success": True,
        "status": "assembled",
        "context": context.to_dict(),
        "assembly": assembled.to_dict(),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _personal_dataset_create(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.api.personal_datasets import (
        DatasetContractError,
        PersonalExample,
        build_personal_manifest,
    )

    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "store unavailable"}
    owner = _personal_owner(request)
    try:
        examples = [PersonalExample(**item) for item in request.params.get("examples", [])]
        manifest = build_personal_manifest(
            owner_id=owner,
            tenant_id=request.principal.tenant_id,
            name=str(request.params.get("name", "personal-dataset")),
            examples=examples,
        )
        record = store.create_personal_dataset(
            {
                "dataset_id": str(request.params.get("dataset_id") or new_id("ds")),
                "owner_id": owner,
                "tenant_id": request.principal.tenant_id,
                "version": "1",
                "manifest": manifest,
            }
        )
    except (DatasetContractError, TypeError, ValueError) as exc:
        return {"success": False, "status": "denied", "error": str(exc)[:300]}
    return {
        "success": True,
        "status": "created",
        "dataset_id": record["dataset_id"],
        "manifest": manifest,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _personal_dataset_list(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "store unavailable"}
    return {
        "success": True,
        "datasets": store.list_personal_datasets(_personal_owner(request)),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _personal_dataset_delete(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "store unavailable"}
    owner = _personal_owner(request)
    dataset_id = str(request.params.get("dataset_id", ""))
    ok = store.delete_personal_dataset(dataset_id, owner)
    return {
        "success": ok,
        "status": "deleted" if ok else "not_found",
        "dataset_id": dataset_id,
        "note": "Deleted datasets are excluded from future training; trained adapters must be retired separately.",
        "protocol_version": PROTOCOL_VERSION,
    }


async def _personal_train(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    """Real owner-scoped CPU LoRA training through the existing backend."""
    import hashlib as _hash

    from synapse.api.personal_datasets import manifest_to_samples
    from synapse.models.regression_guardian import (
        EvaluationReport,
        EvaluationResult,
        RegressionGuardian,
        RegressionPolicy,
        decide,
    )
    from synapse.training.base_training import run_local_lora_training

    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "store unavailable"}
    owner = _personal_owner(request)
    dataset_id = str(request.params.get("dataset_id", ""))
    dataset = store.get_personal_dataset(dataset_id, owner)
    if dataset is None:
        return {"success": False, "status": "denied", "error": "dataset not found for owner"}
    base_model = str(request.params.get("base_model") or "")
    if not base_model:
        return {"success": False, "status": "denied", "error": "base_model is required"}
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    manifest = dataset["manifest"]
    samples = manifest_to_samples(manifest)
    adapter_name = (
        "personal_" + _hash.sha256(f"{owner}|{manifest['digest']}".encode("utf-8")).hexdigest()[:20]
    )
    result = run_local_lora_training(
        base_model=base_model,
        workspace_root=workspace_root,
        samples=samples,
        steps=int(request.params.get("steps", 1)),
        max_length=int(request.params.get("max_length", 96)),
        learning_rate=float(request.params.get("learning_rate", 2e-4)),
        require_gpu=False,
        adapter_name=adapter_name,
    )
    if not result["success"]:
        return {"success": False, "status": result["status"], "result": result}
    adapter_path = Path(result["adapter_path"])

    # Real inference comparison on independent personal holdout + fixed general checks.
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    holdout = [item for item in samples if item.split == "holdout"][:4]
    general = [
        ("instruction_following", "Повтори ровно одно слово: Synapse", "synapse"),
        ("mathematics", "2 + 3 = ? Ответь одной цифрой.", "5"),
        ("russian_language", "Столица России? Ответь одним словом.", "москва"),
    ]

    def measure(adapter):
        os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
        provider = LocalTransformersProvider(base_model, device="cpu", adapter_path=adapter)
        scores: dict[str, list[float]] = {}
        try:
            for index, item in enumerate(holdout):
                text = provider._generate_sync(item.objective, max_new_tokens=24)["content"]
                # Personal acceptance tasks are mapped to the Guardian's
                # instruction-following category; raw personal scores remain
                # in the artifact for user-facing comparison.
                scores.setdefault("instruction_following", []).append(
                    1.0 if item.response.casefold() in str(text).casefold() else 0.0
                )
            for category, prompt, expected in general:
                text = provider._generate_sync(prompt, max_new_tokens=24)["content"]
                scores.setdefault(category, []).append(
                    1.0 if expected in str(text).casefold() else 0.0
                )
        finally:
            del provider
            import gc

            gc.collect()
            clear_local_provider_cache()
            os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
        return scores

    baseline_scores = measure(None)
    candidate_scores = measure(adapter_path)
    results = [
        EvaluationResult(
            category=category,
            dataset_id=manifest["digest"],
            protocol_version=PROTOCOL_VERSION,
            metric="deterministic_answer_match",
            baseline_version="base",
            candidate_version=adapter_name,
            baseline_score=sum(baseline_scores[category]) / len(baseline_scores[category]),
            candidate_score=sum(candidate_scores[category]) / len(candidate_scores[category]),
            confidence=0.6,
            evidence={"n": len(baseline_scores[category])},
        )
        for category in sorted(baseline_scores)
    ]
    report = EvaluationReport(
        report_id=f"personal-{adapter_name}",
        model_id=owner,
        baseline_version="base",
        candidate_version=adapter_name,
        evaluator="personal_cpu_inference",
        results=results,
        training_dataset_ids=[manifest["digest"]],
        holdout_dataset_ids=[manifest["digest"] + ":holdout"],
    )
    policy = RegressionPolicy(required_categories=frozenset(item.category for item in results))
    decision = decide(report, policy, authorized=True)
    guardian = RegressionGuardian(workspace_root)
    guardian.add_report(report)
    artifact = {
        "adapter_path": str(adapter_path),
        "adapter_name": adapter_name,
        "adapter_hash": hashlib.sha256(
            (adapter_path / "adapter_model.safetensors").read_bytes()
        ).hexdigest(),
        "dataset_id": dataset_id,
        "dataset_hash": manifest["digest"],
        "training": result["training"],
        "baseline": baseline_scores,
        "candidate": candidate_scores,
        "decision": decision.model_dump(),
    }
    status = (
        "personal_release_eligible"
        if decision.status == "promote"
        else "keep_candidate" if decision.status == "keep_candidate" else "reject"
    )
    record = store.create_personal_adapter(
        {
            "adapter_id": adapter_name,
            "owner_id": owner,
            "tenant_id": request.principal.tenant_id,
            "base_hash": result["training"]["base_model_hash"],
            "dataset_hash": manifest["digest"],
            "status": status,
            "artifact": artifact,
        }
    )
    return {
        "success": True,
        "status": "training_completed",
        "adapter_id": record["adapter_id"],
        "personal_status": status,
        "guardian": decision.status,
        "weight_update": {
            "trainable_parameters": result["training"]["trainable_parameter_count"],
            "adapter_hash": artifact["adapter_hash"],
        },
        "protocol_version": PROTOCOL_VERSION,
    }


async def _personal_adapters(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "store unavailable"}
    owner = _personal_owner(request)
    active = store.active_personal_adapter(owner)
    return {
        "success": True,
        "adapters": store.list_personal_adapters(owner),
        "active_adapter_id": active["adapter_id"] if active else None,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _personal_activate(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    store = _personal_store(service)
    owner = _personal_owner(request)
    adapter_id = str(request.params.get("adapter_id", ""))
    record = store.get_personal_adapter(adapter_id, owner)
    if record is None:
        return {"success": False, "status": "denied", "error": "adapter not found for owner"}
    if record["status"] != "personal_release_eligible":
        return {"success": False, "status": "denied", "error": "adapter is not release eligible"}
    base_model = str(request.params.get("base_model") or "")
    artifact = record["artifact"]
    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    try:
        provider = LocalTransformersProvider(
            base_model, device="cpu", adapter_path=artifact["adapter_path"]
        )
        output = provider._generate_sync("Повтори ровно одно слово: Synapse", max_new_tokens=8)
        del provider
        import gc

        gc.collect()
        clear_local_provider_cache()
    except Exception as exc:
        return {"success": False, "status": "unavailable", "error": str(exc)[:300]}
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
    previous = store.active_personal_adapter(owner)
    activated = store.activate_personal_adapter(adapter_id, owner)
    return {
        "success": bool(activated),
        "status": "personal_active" if activated else "denied",
        "adapter_id": adapter_id,
        "previous_adapter_id": previous["adapter_id"] if previous else None,
        "health_output": str(output["content"])[:80],
        "protocol_version": PROTOCOL_VERSION,
    }


async def _personal_rollback(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    store = _personal_store(service)
    owner = _personal_owner(request)
    adapters = store.list_personal_adapters(owner)
    active = store.active_personal_adapter(owner)
    if active is None:
        return {"success": False, "status": "denied", "error": "no active personal adapter"}
    target = next(
        (
            item
            for item in adapters
            if item["adapter_id"] != active["adapter_id"]
            and item["status"] in {"personal_active", "personal_release_eligible"}
        ),
        None,
    )
    if target is None:
        # Returning to the base model is a valid rollback when no prior adapter exists.
        with store._connect() as db:
            db.execute("UPDATE personal_adapters SET active=0 WHERE owner_id=?", (owner,))
        return {
            "success": True,
            "status": "rolled_back_to_base",
            "previous_adapter_id": active["adapter_id"],
            "protocol_version": PROTOCOL_VERSION,
        }
    activated = store.activate_personal_adapter(target["adapter_id"], owner)
    return {
        "success": bool(activated),
        "status": "rolled_back" if activated else "denied",
        "restored_adapter_id": target["adapter_id"],
        "previous_adapter_id": active["adapter_id"],
        "protocol_version": PROTOCOL_VERSION,
    }


# ----------------------------------------------------------------------
# Autonomous verified learning handlers
# ----------------------------------------------------------------------
def _evaluate_learning_candidate(
    *,
    base_model: str,
    adapter_path: Path | None,
    exam: list[Any],
    general: list[tuple[str, str, str]],
) -> dict[str, list[float]]:
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    provider = LocalTransformersProvider(base_model, device="cpu", adapter_path=adapter_path)
    scores: dict[str, list[float]] = {}
    try:
        for task in exam:
            text = provider._generate_sync(task.prompt, max_new_tokens=24)["content"]
            scores.setdefault("coding", []).append(
                1.0 if task.expected in str(text).casefold() else 0.0
            )
        for category, prompt, expected in general:
            text = provider._generate_sync(prompt, max_new_tokens=24)["content"]
            scores.setdefault(category, []).append(1.0 if expected in str(text).casefold() else 0.0)
    finally:
        del provider
        import gc

        gc.collect()
        clear_local_provider_cache()
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
    return scores


async def _math_verify_fraction(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    """Deterministic fraction check via the existing gate; not neural learning."""
    import re
    from fractions import Fraction

    expression = str(request.params.get("expression", "")).strip()
    pattern = r"(-?\d+)/(\d+)\s*([+-])\s*(-?\d+)/(\d+)\s*=\s*(-?\d+)/(\d+)"
    match = re.search(pattern, expression)
    if not match:
        return {
            "success": False,
            "status": "invalid_expression",
            "error": "expected a/b + c/d = e/f",
        }
    a, b, op, c, d, e, f = match.groups()
    if int(b) == 0 or int(d) == 0 or int(f) == 0:
        return {
            "success": False,
            "status": "invalid_expression",
            "error": "denominator must not be zero",
        }
    left = Fraction(int(a), int(b))
    right = Fraction(int(c), int(d))
    result = left + right if op == "+" else left - right
    claimed = Fraction(int(e), int(f))
    correct = claimed == result
    return {
        "success": True,
        "status": "verified",
        "correct": correct,
        "canonical_result": f"{result.numerator}/{result.denominator}",
        "error_type": "no_error" if correct else "incorrect_final_answer",
        "explanation": (
            f"Точный результат: {result.numerator}/{result.denominator}; "
            + ("заявленный ответ совпадает" if correct else "заявленный ответ не совпадает")
        ),
        "capability": "deterministic_tool",
        "neural_learning_gain": False,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _model_upgrade_propose(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.models.model_upgrade import build_qwen3_proposal

    proposal = build_qwen3_proposal(getattr(service, "workspace_root", Path.cwd()))
    return {
        "success": True,
        "status": "awaiting_owner_approval",
        "proposal": proposal.to_dict(),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _model_upgrade_download(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    """Approval-bound download of a pinned, first-party open-weight checkpoint."""
    import hashlib as _hash

    from synapse.models.model_upgrade import (
        QWEN3_REPO,
        QWEN3_REVISION,
        QWEN3_SHARDS,
        build_qwen3_proposal,
    )

    if request.approval is None:
        return {"success": False, "status": "denied", "error": "owner approval is required"}
    proposal = build_qwen3_proposal(getattr(service, "workspace_root", Path.cwd()))
    if (
        str(request.params.get("repo") or "") != QWEN3_REPO
        or str(request.params.get("revision") or "") != QWEN3_REVISION
    ):
        return {"success": False, "status": "denied", "error": "checkpoint identity mismatch"}
    try:
        from huggingface_hub import snapshot_download
        from synapse.models.registry import ModelManifest, get_model_registry
    except ImportError as exc:
        return {"success": False, "status": "unavailable", "error": str(exc)}
    root = get_model_registry().root
    target = root / QWEN3_REPO.replace("/", "--")
    try:
        path = Path(
            snapshot_download(
                repo_id=QWEN3_REPO,
                revision=QWEN3_REVISION,
                local_dir=str(target),
                allow_patterns=[
                    "*.json",
                    "*.txt",
                    "LICENSE",
                    "README.md",
                    "*.safetensors",
                ],
            )
        )
        for shard in QWEN3_SHARDS:
            item = path / shard["path"]
            if not item.is_file():
                raise RuntimeError(f"missing shard: {shard['path']}")
            digest = _hash.sha256(item.read_bytes()).hexdigest()
            if digest != shard["sha256"]:
                raise RuntimeError(f"checksum mismatch: {shard['path']}")
        get_model_registry().declare(
            ModelManifest(
                model_id=QWEN3_REPO,
                source=QWEN3_REPO,
                revision=QWEN3_REVISION,
                local_path=str(path),
                status="downloaded",
                license="apache-2.0",
                metadata={"verified": True, "proposal_id": proposal.proposal_id},
            )
        )
    except Exception as exc:
        return {
            "success": False,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}"[:400],
        }
    return {
        "success": True,
        "status": "downloaded",
        "model_id": QWEN3_REPO,
        "path": str(path),
        "proposal_id": proposal.proposal_id,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _learning_goal(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.core.invocation import InvocationRequest as NestedRequest
    from synapse.learning.autonomous import parse_learning_goal

    store = _personal_store(service)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "store unavailable"}
    owner = _owner_id(request)
    goal = parse_learning_goal(
        raw_request=str(request.params.get("request", "")),
        owner_id=owner,
        tenant_id=request.principal.tenant_id,
        budget_usd=float(request.params.get("budget_usd", 0)),
        deadline=request.params.get("deadline"),
    )
    personal_goal_id = f"goal_{goal.goal_id}"
    created = await service.invoke(
        NestedRequest(
            principal=request.principal,
            action_type="personal",
            action_name="goal_create",
            params={
                "goal_id": personal_goal_id,
                "owner_id": owner,
                "description": goal.objective,
                "desired_outcome": f"Competency {goal.target_proficiency} on {goal.topic}",
                "acceptance_criteria": list(goal.required_competencies),
                "milestones": [
                    {
                        "id": name,
                        "action": "learning/status",
                        "goal_id": goal.goal_id,
                        "title": name,
                        "depends_on": [],
                    }
                    for name in goal.milestones
                ],
                "priority": goal.priority,
                "budget_usd": goal.budget_usd,
            },
            idempotency_key=f"learning:{goal.goal_id}:goal",
            task_id=request.task_id,
            trace_id=request.trace_id,
        )
    )
    if not created.success:
        return {"success": False, "status": created.status.value, "error": created.error}
    try:
        store.create_learning_goal(
            {
                "goal_id": goal.goal_id,
                "owner_id": owner,
                "tenant_id": request.principal.tenant_id,
                "contract": goal.to_dict(),
            }
        )
    except ValueError:
        pass  # idempotent replay
    return {
        "success": True,
        "status": "planned",
        "goal_id": goal.goal_id,
        "personal_goal_id": personal_goal_id,
        "contract": goal.to_dict(),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _learning_plan(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.learning.autonomous import (
        LearningGoal,
        build_curriculum,
        official_source,
    )
    from synapse.learning.model_selection import discover_candidates

    store = _personal_store(service)
    goal = (
        store.get_learning_goal(str(request.params.get("goal_id", "")), _owner_id(request))
        if store
        else None
    )
    if goal is None:
        return {"success": False, "status": "denied", "error": "learning goal not found for owner"}
    contract = goal["contract"]
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd()))
    curriculum = [item.to_dict() for item in build_curriculum(LearningGoal(**contract))]
    return {
        "success": True,
        "status": "planned",
        "goal_id": goal["goal_id"],
        "curriculum": curriculum,
        "sources": [official_source().to_dict()],
        "candidates": [item.to_dict() for item in discover_candidates(workspace_root)],
        "status_fields": goal["status"],
        "protocol_version": PROTOCOL_VERSION,
    }


async def _learning_curriculum(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.learning.curriculum_pdf import (
        OFFICIAL_PDF_URL,
        fetch_curriculum_pdf,
    )
    from synapse.learning.source_acquisition import SourceAcquisitionError

    store = _personal_store(service)
    goal = (
        store.get_learning_goal(str(request.params.get("goal_id", "")), _owner_id(request))
        if store
        else None
    )
    if goal is None:
        return {"success": False, "status": "denied", "error": "learning goal not found for owner"}
    try:
        document = fetch_curriculum_pdf(
            workspace_root=str(getattr(service, "workspace_root", Path.cwd())),
            url=str(request.params.get("url") or OFFICIAL_PDF_URL),
        )
    except SourceAcquisitionError as exc:
        return {"success": False, "status": "denied", "error": str(exc)[:300]}
    payload = document.to_dict()
    verified = document.extraction_status == "extracted"
    store.update_learning_goal(
        goal["goal_id"],
        _owner_id(request),
        "curriculum_verified" if verified else "source_unavailable",
        0.25 if verified else goal["progress"],
        {"stage": "curriculum_pdf", "document": payload},
    )
    return {
        "success": verified,
        "status": "curriculum_verified" if verified else "source_unavailable",
        "goal_id": goal["goal_id"],
        "document": payload,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _learning_teacher(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    import uuid

    from synapse.learning.teacher import (
        TeacherPolicyStore,
        execute_teacher_request,
    )

    store = _personal_store(service)
    owner = _owner_id(request)
    goal = store.get_learning_goal(str(request.params.get("goal_id", "")), owner)
    if goal is None:
        return {"success": False, "status": "denied", "error": "learning goal not found for owner"}
    policies = TeacherPolicyStore(getattr(service, "workspace_root", Path.cwd()))
    policy = policies.get(
        owner,
        str(request.params.get("provider_id", "")),
        str(request.params.get("model_id", "")),
    )
    if policy is None:
        return {
            "success": False,
            "status": "teacher_unavailable",
            "error": "no owner-approved teacher policy for this provider/model",
        }
    request_id = f"teacher-{uuid.uuid4().hex}"
    outcome = execute_teacher_request(
        router=getattr(service, "omnirouter", None),
        policy=policy,
        use=str(request.params.get("use", "curriculum_planning")),
        prompt=str(request.params.get("prompt", "")),
        request_id=request_id,
    )
    store.update_learning_goal(
        goal["goal_id"],
        owner,
        goal["status"],
        goal["progress"],
        {"stage": "teacher", "outcome": outcome.to_dict()},
    )
    return {
        "success": outcome.status == "completed",
        "status": outcome.status,
        "outcome": outcome.to_dict(),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _learning_sources(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    """Fetch an allow-listed official source and ground the curriculum."""
    from synapse.learning.source_acquisition import (
        SourceAcquisitionError,
        fetch_official_source,
    )

    store = _personal_store(service)
    goal = (
        store.get_learning_goal(str(request.params.get("goal_id", "")), _owner_id(request))
        if store
        else None
    )
    if goal is None:
        return {"success": False, "status": "denied", "error": "learning goal not found for owner"}
    try:
        source = fetch_official_source(
            workspace_root=str(getattr(service, "workspace_root", Path.cwd())),
            url=str(request.params.get("url") or "https://edsoo.ru/rabochie-programmy/"),
        )
    except SourceAcquisitionError as exc:
        return {"success": False, "status": "denied", "error": str(exc)[:300]}
    payload = source.to_dict()
    store.update_learning_goal(
        goal["goal_id"],
        _owner_id(request),
        "sources_verified" if source.verification["verified"] else "source_unavailable",
        0.2 if source.verification["verified"] else goal["progress"],
        {"stage": "sources", "source": payload},
    )
    return {
        "success": bool(source.verification["verified"]),
        "status": "source_verified" if source.verification["verified"] else "source_unavailable",
        "goal_id": goal["goal_id"],
        "source": payload,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _learning_corpus(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.api.personal_datasets import PersonalExample, build_personal_manifest
    from synapse.core.invocation import InvocationRequest as NestedRequest
    from synapse.learning.autonomous import (
        corpus_quality_report,
        generate_diverse_corpus,
    )

    store = _personal_store(service)
    goal = (
        store.get_learning_goal(str(request.params.get("goal_id", "")), _owner_id(request))
        if store
        else None
    )
    if goal is None:
        return {"success": False, "status": "denied", "error": "learning goal not found for owner"}
    owner = _owner_id(request)
    records = generate_diverse_corpus(count=int(request.params.get("count", 20)))
    quality = corpus_quality_report(records)
    examples = [
        PersonalExample(**item.to_example(owner, request.principal.tenant_id)) for item in records
    ]
    manifest = build_personal_manifest(
        owner_id=owner,
        tenant_id=request.principal.tenant_id,
        name=f"learning-{goal['goal_id']}",
        examples=examples,
    )
    dataset_id = f"ds-{goal['goal_id']}"
    created = await service.invoke(
        NestedRequest(
            principal=request.principal,
            action_type="personal_learning",
            action_name="dataset_create",
            params={
                "dataset_id": dataset_id,
                "name": f"learning-{goal['goal_id']}",
                "examples": [asdict(item) for item in examples],
            },
            idempotency_key=f"learning:{goal['goal_id']}:corpus",
            task_id=request.task_id,
            trace_id=request.trace_id,
        )
    )
    if not created.success:
        return {"success": False, "status": created.status.value, "error": created.error}
    store.update_learning_goal(
        goal["goal_id"],
        owner,
        "corpus_verified",
        0.4,
        {"stage": "corpus", "quality": quality, "dataset_id": dataset_id},
    )
    return {
        "success": True,
        "status": "corpus_verified",
        "goal_id": goal["goal_id"],
        "dataset_id": dataset_id,
        "quality": quality,
        "records": [item.to_dict() for item in records],
        "protocol_version": PROTOCOL_VERSION,
    }


async def _learning_train(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.learning.autonomous import diverse_fraction_exam
    from synapse.models.regression_guardian import (
        EvaluationReport,
        EvaluationResult,
        RegressionPolicy,
        decide,
    )
    from synapse.training.base_training import run_local_lora_training
    from synapse.api.personal_datasets import manifest_to_samples

    store = _personal_store(service)
    owner = _owner_id(request)
    goal = store.get_learning_goal(str(request.params.get("goal_id", "")), owner) if store else None
    if goal is None:
        return {"success": False, "status": "denied", "error": "learning goal not found for owner"}
    base_model = str(request.params.get("base_model") or "")
    dataset_id = f"ds-{goal['goal_id']}"
    dataset = store.get_personal_dataset(dataset_id, owner)
    if dataset is None or not base_model:
        return {"success": False, "status": "conflict", "error": "dataset or base model missing"}
    workspace_root = Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()
    samples = manifest_to_samples(dataset["manifest"])
    adapter_name = (
        "learn_"
        + hashlib.sha256(
            f"{owner}|{goal['goal_id']}|{dataset['manifest']['digest']}".encode()
        ).hexdigest()[:20]
    )
    result = run_local_lora_training(
        base_model=base_model,
        workspace_root=workspace_root,
        samples=samples,
        steps=int(request.params.get("steps", 1)),
        max_length=int(request.params.get("max_length", 96)),
        require_gpu=False,
        adapter_name=adapter_name,
    )
    if not result["success"]:
        return {"success": False, "status": result["status"], "result": result}
    adapter_path = Path(result["adapter_path"])
    exam = diverse_fraction_exam()
    general = [
        ("instruction_following", "Повтори ровно одно слово: Synapse", "synapse"),
        ("russian_language", "Столица России? Ответь одним словом.", "москва"),
    ]
    baseline = _evaluate_learning_candidate(
        base_model=base_model, adapter_path=None, exam=exam, general=general
    )
    candidate = _evaluate_learning_candidate(
        base_model=base_model, adapter_path=adapter_path, exam=exam, general=general
    )
    results = [
        EvaluationResult(
            category=category,
            dataset_id="learning-sealed-exam",
            protocol_version=PROTOCOL_VERSION,
            metric="deterministic_answer_match",
            baseline_version="base",
            candidate_version=adapter_name,
            baseline_score=sum(baseline[category]) / len(baseline[category]),
            candidate_score=sum(candidate[category]) / len(candidate[category]),
            confidence=0.6,
            evidence={"n": len(baseline[category])},
        )
        for category in sorted(baseline)
    ]
    report = EvaluationReport(
        report_id=f"learning-{adapter_name}",
        model_id=owner,
        baseline_version="base",
        candidate_version=adapter_name,
        evaluator="subject_exam_cpu",
        results=results,
        training_dataset_ids=[dataset["manifest"]["digest"]],
        holdout_dataset_ids=["learning-sealed-exam"],
    )
    decision = decide(
        report,
        RegressionPolicy(required_categories=frozenset(item.category for item in results)),
        authorized=True,
    )
    artifact = {
        "adapter_path": str(adapter_path),
        "adapter_name": adapter_name,
        "adapter_hash": hashlib.sha256(
            (adapter_path / "adapter_model.safetensors").read_bytes()
        ).hexdigest(),
        "dataset_hash": dataset["manifest"]["digest"],
        "training": result["training"],
        "baseline": baseline,
        "candidate": candidate,
        "decision": decision.model_dump(),
    }
    status = (
        "personal_release_eligible"
        if decision.status == "promote"
        else "keep_candidate" if decision.status == "keep_candidate" else "reject"
    )
    store.create_personal_adapter(
        {
            "adapter_id": adapter_name,
            "owner_id": owner,
            "tenant_id": request.principal.tenant_id,
            "base_hash": result["training"]["base_model_hash"],
            "dataset_hash": dataset["manifest"]["digest"],
            "status": status,
            "artifact": artifact,
        }
    )
    store.update_learning_goal(
        goal["goal_id"],
        owner,
        "training_completed",
        0.8,
        {"stage": "training", "decision": decision.status, "adapter_id": adapter_name},
    )
    return {
        "success": True,
        "status": "training_completed",
        "goal_id": goal["goal_id"],
        "adapter_id": adapter_name,
        "learning_status": status,
        "guardian": decision.status,
        "baseline": baseline,
        "candidate": candidate,
        "weight_update": artifact["adapter_hash"],
        "protocol_version": PROTOCOL_VERSION,
    }


async def _learning_status(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    store = _personal_store(service)
    owner = _owner_id(request)
    if store is None:
        return {"success": False, "status": "unavailable", "error": "store unavailable"}
    goal = store.get_learning_goal(str(request.params.get("goal_id", "")), owner)
    if goal is None:
        return {"success": False, "status": "denied", "error": "learning goal not found for owner"}
    return {
        "success": True,
        "status": goal["status"],
        "goal_id": goal["goal_id"],
        "progress": goal["progress"],
        "evidence": goal["evidence"],
        "protocol_version": PROTOCOL_VERSION,
    }


# ----------------------------------------------------------------------
# Growth network and autonomy
# ----------------------------------------------------------------------
def _growth_workspace(service: Any) -> Path:
    return Path(getattr(service, "workspace_root", Path.cwd())).expanduser().resolve()


def _growth_network(service: Any):
    from synapse.growth import get_growth_network

    return get_growth_network(_growth_workspace(service))


def _growth_autonomy(service: Any):
    from synapse.growth import get_autonomy_loop

    workspace = _growth_workspace(service)
    return get_autonomy_loop(workspace, growth_network=_growth_network(service))


async def _growth_consolidate(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    summary = _growth_network(service).consolidate()
    return {
        "consolidated": True,
        "summary": summary,
        "protocol_version": PROTOCOL_VERSION,
    }


async def _growth_record(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    params = request.params
    result = _growth_network(service).record_execution(
        task=str(params.get("task") or "").strip(),
        skill=str(params.get("skill") or "").strip(),
        provider=params.get("provider"),
        model=params.get("model"),
        success=bool(params.get("success", True)),
        error=params.get("error"),
        latency_ms=params.get("latency_ms"),
        session_id=params.get("session_id"),
    )
    return {**result, "protocol_version": PROTOCOL_VERSION}


async def _growth_autonomy_pause(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    return {
        "status": _growth_autonomy(service).pause(),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _growth_autonomy_resume(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    return {
        "status": _growth_autonomy(service).resume(),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _growth_autonomy_tick(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    loop = _growth_autonomy(service)
    cycle = await loop.tick()
    return {
        "cycle": cycle,
        "status": loop.status(),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _growth_autonomy_train(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    loop = _growth_autonomy(service)
    outcome = await loop.train_now(force=bool(request.params.get("force", False)))
    return {
        **outcome,
        "status": loop.status(),
        "protocol_version": PROTOCOL_VERSION,
    }


async def _growth_autonomy_self_study(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    loop = _growth_autonomy(service)
    result = await asyncio.to_thread(
        loop.self_study_now,
        max_records=int(request.params.get("max_records", 8)),
    )
    # A pass that creates zero new (already-known) records is still a
    # successful, idempotent operation, not an execution failure.
    if isinstance(result, dict) and "error" not in result:
        result = {**result, "success": True}
    return {
        **result,
        "status": loop.status(),
        "protocol_version": PROTOCOL_VERSION,
    }


# ----------------------------------------------------------------------
# Learning engine helpers (read-only analysis + prompt optimization)
# ----------------------------------------------------------------------


async def _learning_patterns(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.learning.engine import get_learning_engine

    engine = get_learning_engine()
    insights = await engine.analyze_patterns()
    return insights


async def _learning_optimize_prompts(
    request: InvocationRequest, service: Any = None
) -> dict[str, Any]:
    from synapse.learning.engine import get_learning_engine

    engine = get_learning_engine()
    result = await engine.optimize_prompts(str(request.params.get("agent_name", "runtime_agent")))
    return result


# ----------------------------------------------------------------------
# Benchmark execution
# ----------------------------------------------------------------------


async def _benchmark_run(request: InvocationRequest, service: Any = None) -> dict[str, Any]:
    from synapse.harnesses.hallmark import get_hallmark_harness

    harness = get_hallmark_harness()
    report = await harness.run_benchmark(
        suite_id=str(request.params.get("suite_id", "core_eval_v1"))
    )
    return report.to_dict()


# ----------------------------------------------------------------------
# Registration
# ----------------------------------------------------------------------
def register_platform_actions(service: Any) -> None:
    """Register every action the HTTP layer is allowed to execute."""
    service.register(
        ActionManifest(
            action_type="math",
            action_name="verify_fraction",
            required_capabilities=("code:analyze",),
            risk_level=1,
            requires_approval=False,
            resource_scope="none",
            description="Deterministic exact fraction verification (not model training).",
        ),
        _math_verify_fraction,
    )

    service.register(
        ActionManifest(
            action_type="security",
            action_name="audit_scan",
            required_capabilities=("fs:read",),
            risk_level=1,
            requires_approval=False,
            resource_scope="workspace",
            description="Read-only security audit of a workspace directory.",
        ),
        lambda request: _security_audit(
            request, workspace_root=getattr(service, "workspace_root", None)
        ),
    )

    async def _bound_llm_route(request: InvocationRequest) -> dict[str, Any]:
        return await _llm_route_execute(
            request,
            router=getattr(service, "omnirouter", None),
            budget_ledger=getattr(service, "budget_ledger", None),
        )

    service.register(
        ActionManifest(
            action_type="llm",
            action_name="route_execute",
            required_capabilities=("llm:route",),
            risk_level=2,  # network egress + metered provider + user data
            requires_approval=False,
            checkpoint_policy=CheckpointPolicy.NONE,
            idempotency_required=False,  # client may opt in; no double charge
            resource_scope="none",
            description="Route and execute one metered LLM completion through OmniRouter.",
        ),
        _bound_llm_route,
    )

    service.register(
        ActionManifest(
            action_type="memory",
            action_name="create",
            required_capabilities=("memory:write",),
            risk_level=2,
            idempotency_required=False,  # client may opt in via idempotency_key
            description="Create one tenant-owned memory note.",
        ),
        _memory_create,
    )

    service.register(
        ActionManifest(
            action_type="memory",
            action_name="delete",
            required_capabilities=("memory:write",),
            risk_level=2,
            idempotency_required=False,
            description="Delete one tenant-owned memory note (bulk delete is not authorised).",
        ),
        _memory_delete,
    )

    service.register(
        ActionManifest(
            action_type="replica",
            action_name="import",
            required_capabilities=("replication:import",),
            risk_level=4,
            requires_approval=True,
            idempotency_required=True,
            description="Import a verified replica bundle into the workspace.",
        ),
        _replica_import,
    )

    service.register(
        ActionManifest(
            action_type="replica",
            action_name="export",
            required_capabilities=("replication:export",),
            risk_level=2,
            requires_approval=False,
            idempotency_required=False,
            description="Export a verified replica bundle from the workspace.",
        ),
        _replica_export,
    )

    async def _bound_provider_create(request: InvocationRequest) -> dict[str, Any]:
        return await _provider_create(
            request, credentials=getattr(service, "credential_store", None)
        )

    async def _bound_provider_update(request: InvocationRequest) -> dict[str, Any]:
        return await _provider_update(
            request, credentials=getattr(service, "credential_store", None)
        )

    async def _bound_provider_delete(request: InvocationRequest) -> dict[str, Any]:
        return await _provider_delete(request, service=service)

    for operation, handler, risk, approval, idem in (
        ("create", _bound_provider_create, 4, True, True),
        ("update", _bound_provider_update, 4, True, True),
        ("delete", _bound_provider_delete, 4, True, True),
        ("priority", _provider_priority, 3, None, False),
        ("test", _provider_test, 2, False, False),
    ):
        service.register(
            ActionManifest(
                action_type="provider",
                action_name=operation,
                required_capabilities=("provider:write",),
                risk_level=risk,
                requires_approval=approval,
                idempotency_required=idem,
                description=f"Provider configuration change: {operation}.",
            ),
            handler,
        )

    async def _bound_training_start(request: InvocationRequest) -> dict[str, Any]:
        return await _training_start(request, service=service)

    for operation, handler, capability, risk, approval in (
        ("train", _bound_training_start, "model:train", 4, True),
        ("cancel", _training_cancel, "model:train", 2, False),
        ("snapshot", _dataset_snapshot, "model:train", 2, False),
        ("adapter_activate", _adapter_activate, "model:activate", 4, True),
        ("declare", _model_declare, "model:manage", 3, True),
        ("download", _model_download, "model:download", 4, True),
        ("activate", _model_activate, "model:activate", 4, True),
        ("delete", _model_delete, "model:manage", 4, True),
    ):
        service.register(
            ActionManifest(
                action_type="model",
                action_name=operation,
                required_capabilities=(capability,),
                risk_level=risk,
                requires_approval=approval,
                idempotency_required=operation
                not in {"train", "cancel", "snapshot", "adapter_activate"},
                resource_scope="workspace",
                description=f"Model lifecycle operation: {operation}.",
            ),
            handler,
        )

    for name, handler, capabilities, risk, approval, scope in (
        ("context", _personal_context, ("memory:read",), 1, False, "none"),
        ("dataset_create", _personal_dataset_create, ("memory:write",), 2, False, "none"),
        ("dataset_list", _personal_dataset_list, ("memory:read",), 1, False, "none"),
        ("dataset_delete", _personal_dataset_delete, ("memory:write",), 2, False, "none"),
        ("train", _personal_train, ("model:train", "memory:read"), 4, True, "workspace"),
        ("adapters", _personal_adapters, ("model:manage",), 1, False, "none"),
        ("activate", _personal_activate, ("model:activate",), 3, True, "none"),
        ("rollback", _personal_rollback, ("model:activate",), 3, True, "none"),
    ):

        async def _bound_personal_learning(
            request: InvocationRequest, _handler=handler
        ) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="personal_learning",
                action_name=name,
                required_capabilities=capabilities,
                risk_level=risk,
                requires_approval=approval,
                idempotency_required=name in {"train", "activate", "rollback"},
                resource_scope=scope,
                description=f"Owner-scoped personal learning: {name}.",
            ),
            _bound_personal_learning,
        )

    for name, handler, capabilities, risk, approval, scope in (
        ("upgrade_propose", _model_upgrade_propose, ("model:manage",), 1, False, "none"),
        ("upgrade_download", _model_upgrade_download, ("model:download",), 5, True, "workspace"),
        ("goal", _learning_goal, ("goal:manage",), 2, False, "none"),
        ("plan", _learning_plan, ("goal:read",), 1, False, "none"),
        ("sources", _learning_sources, ("network:http",), 3, True, "none"),
        ("curriculum", _learning_curriculum, ("network:http",), 3, True, "none"),
        ("teacher", _learning_teacher, ("network:http",), 4, True, "none"),
        ("corpus", _learning_corpus, ("memory:write",), 2, False, "none"),
        ("train", _learning_train, ("model:train",), 4, True, "workspace"),
        ("status", _learning_status, ("goal:read",), 1, False, "none"),
    ):

        async def _bound_learning(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="learning",
                action_name=name,
                required_capabilities=capabilities,
                risk_level=risk,
                requires_approval=approval,
                idempotency_required=name in {"train", "goal", "corpus"},
                resource_scope=scope,
                description=f"Autonomous verified learning: {name}.",
            ),
            _bound_learning,
        )

    for action_name, handler, capability, risk in (
        ("profile_get", _profile_get, "profile:read", 1),
        ("profile_update", _profile_update, "profile:write", 2),
        ("goal_create", _goal_create, "goal:manage", 2),
        ("goal_get", _goal_get, "goal:read", 1),
        ("goal_list", _goal_list, "goal:read", 1),
        ("goal_update", _goal_update, "goal:manage", 2),
        ("goal_decide", _goal_decide, "goal:manage", 3),
        ("goal_run", _goal_run, "goal:manage", 2),
        ("memory_create", _memory_personal_create, "memory:write", 2),
        ("memory_list", _memory_personal_list, "memory:read", 1),
        ("memory_get", _memory_personal_get, "memory:read", 1),
        ("memory_search", _memory_personal_search, "memory:read", 1),
        ("memory_update", _memory_personal_update, "memory:write", 2),
        ("memory_delete", _memory_personal_delete, "memory:write", 2),
        ("memory_export", _memory_personal_export, "memory:read", 1),
    ):

        async def _bound_personal(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="personal",
                action_name=action_name,
                required_capabilities=(capability,),
                risk_level=risk,
                requires_approval=risk >= 3,
                idempotency_required=False,
                description=f"Personal AI operation: {action_name}.",
            ),
            _bound_personal,
        )

    async def _bound_project_analyze(request: InvocationRequest) -> dict[str, Any]:
        return await _project_analyze(request, service=service)

    async def _bound_project_milestone(request: InvocationRequest) -> dict[str, Any]:
        return await _project_milestone(request, service=service)

    async def _bound_project_analysis_list(request: InvocationRequest) -> dict[str, Any]:
        return await _project_analysis_list(request, service=service)

    service.register(
        ActionManifest(
            action_type="project",
            action_name="analysis_list",
            required_capabilities=("goal:read",),
            risk_level=1,
            requires_approval=False,
            resource_scope="none",
            description="List the owner's durable project analysis versions.",
        ),
        _bound_project_analysis_list,
    )

    service.register(
        ActionManifest(
            action_type="project",
            action_name="milestone",
            required_capabilities=("code:analyze",),
            risk_level=1,
            requires_approval=False,
            resource_scope="none",
            description=(
                "Verify one project milestone against a durable analysis snapshot. "
                "The target comes from server-owned workflow state, not client input."
            ),
        ),
        _bound_project_milestone,
    )

    for name, handler, capabilities, risk, approval, scope in (
        ("plan_fix", _code_plan_fix, ("code:analyze", "goal:manage"), 2, False, "none"),
        ("propose_patch", _code_propose_patch, ("code:analyze",), 1, False, "none"),
        ("propose_model_patch", _code_propose_model_patch, ("code:analyze",), 1, False, "none"),
        ("prepare_disposable", _code_prepare_disposable, ("code:analyze",), 1, False, "none"),
        ("prepare_transfer", _code_prepare_transfer, ("code:analyze",), 1, False, "none"),
        ("resume", _code_resume, ("code:analyze",), 1, False, "none"),
        ("run_tests", _code_run_tests, ("code:analyze", "fs:read"), 3, True, "workspace"),
        (
            "verify_fix",
            _code_verify_fix,
            ("code:analyze", "memory:write", "goal:manage"),
            2,
            False,
            "none",
        ),
        ("status", _code_status, ("code:analyze",), 1, False, "none"),
        ("status_list", _code_status_list, ("code:analyze",), 1, False, "none"),
    ):

        async def _bound_code(request: InvocationRequest, _handler=handler) -> dict[str, Any]:
            return await _handler(request, service=service)

        service.register(
            ActionManifest(
                action_type="code",
                action_name=name,
                required_capabilities=capabilities,
                risk_level=risk,
                requires_approval=approval,
                idempotency_required=name in {"run_tests", "verify_fix"},
                resource_scope=scope,
                description=f"Coding workflow stage: {name}.",
            ),
            _bound_code,
        )

    service.register(
        ActionManifest(
            action_type="project",
            action_name="analyze",
            required_capabilities=("fs:read", "memory:write", "goal:manage"),
            risk_level=2,
            requires_approval=False,
            resource_scope="workspace",
            idempotency_required=True,
            description=(
                "Read an allowed project folder, persist a grounded project memory "
                "and create verifiable milestones in a durable goal."
            ),
        ),
        _bound_project_analyze,
    )

    service.register(
        ActionManifest(
            action_type="computer",
            action_name="inspect",
            required_capabilities=("computer:inspect",),
            risk_level=1,
            requires_approval=False,
            resource_scope="workspace",
            description="Read-only local computer diagnostics (no env, files or processes).",
        ),
        _computer_inspect,
    )

    async def _bound_node_inspect(request: InvocationRequest) -> dict[str, Any]:
        return await _node_inspect(request, service=service)

    service.register(
        ActionManifest(
            action_type="node",
            action_name="inspect",
            required_capabilities=("node:inspect",),
            risk_level=1,
            requires_approval=False,
            idempotency_required=False,
            description="Authorized read-only inspection of a trusted node.",
        ),
        _bound_node_inspect,
    )

    service.register(
        ActionManifest(
            action_type="agent",
            action_name="invoke",
            required_capabilities=("agent:invoke",),
            risk_level=4,
            requires_approval=True,
            idempotency_required=True,
            resource_scope="workspace",
            description="Invoke one external agent with explicitly delegated capabilities.",
        ),
        _agent_invoke,
    )

    service.register(
        ActionManifest(
            action_type="agent",
            action_name="connect",
            required_capabilities=("agent:invoke",),
            risk_level=3,
            requires_approval=None,
            idempotency_required=True,
            description="Discover and persist an external agent CLI connection.",
        ),
        _agent_connect,
    )

    service.register(
        ActionManifest(
            action_type="routing",
            action_name="update_policy",
            required_capabilities=("routing:write",),
            risk_level=4,
            requires_approval=True,
            idempotency_required=True,
            description="Update persisted routing/runtime policy.",
        ),
        _routing_update_policy,
    )

    agent_controller = getattr(service, "agent_lifecycle", None)
    for operation, risk, approval in (
        ("start", 3, None),
        ("stop", 2, False),  # emergency stop stays available, but is authenticated + audited
        ("update_config", 3, None),
    ):
        service.register(
            ActionManifest(
                action_type="agent",
                action_name=operation,
                required_capabilities=("agent:lifecycle",),
                risk_level=risk,
                requires_approval=approval,
                idempotency_required=False,
                description=f"Agent lifecycle operation: {operation}.",
            ),
            _agent_action(agent_controller, operation),
        )

    service.register(
        ActionManifest(
            action_type="task",
            action_name="orchestrator.handle",
            required_capabilities=("fs:read", "llm:route"),
            risk_level=1,
            requires_approval=False,
            checkpoint_policy=CheckpointPolicy.NONE,
            description="Orchestrator cognitive cycle for one task.",
        ),
        _orchestrator,
    )

    from synapse.skills.library import get_skill_library

    for skill in get_skill_library().list_skills():
        path_parameters = {"target_dir", "file_path", "path", "directory", "dir"}
        skill_risk = int(skill.risk_level)
        service.register(
            ActionManifest(
                action_type="skill",
                action_name=skill.id,
                required_capabilities=tuple(skill.required_capabilities),
                risk_level=skill_risk,
                requires_approval=skill_risk >= approval_risk_threshold(),
                idempotency_required=skill_risk >= 2,
                resource_scope=(
                    "workspace"
                    if any(item.name in path_parameters for item in skill.parameters)
                    else "none"
                ),
                description=f"Skill: {skill.name}",
            ),
            _skill,
        )

    from synapse.interfaces.slash_engine import get_slash_engine

    for command in get_slash_engine().list_commands():
        command_risk = _SLASH_RISK.get(command.name, 3)
        service.register(
            ActionManifest(
                action_type="slash",
                action_name=command.name,
                required_capabilities=("slash:execute",),
                risk_level=command_risk,
                requires_approval=command_risk >= approval_risk_threshold(),
                resource_scope=(
                    "workspace" if command.name in {"audit", "ast", "patch"} else "none"
                ),
                description=f"Slash command: /{command.name}",
            ),
            _slash,
        )

    for action in BROWSER_READ_ONLY:
        service.register(
            ActionManifest(
                action_type="browser",
                action_name=action,
                required_capabilities=("browser:navigate",),
                risk_level=1,
                requires_approval=False,
                description=f"Read-only browser action: {action}",
            ),
            _browser,
        )
    for action in BROWSER_MUTATING:
        service.register(
            ActionManifest(
                action_type="browser",
                action_name=action,
                required_capabilities=("browser:navigate", "browser:automation"),
                risk_level=3,
                requires_approval=True,
                idempotency_required=True,
                description=f"Mutating browser action: {action}",
            ),
            _browser,
        )

    # Growth network + autonomy (mutating operations go through the gate).
    async def _bound_growth_consolidate(request: InvocationRequest) -> dict[str, Any]:
        return await _growth_consolidate(request, service=service)

    async def _bound_growth_record(request: InvocationRequest) -> dict[str, Any]:
        return await _growth_record(request, service=service)

    async def _bound_growth_autonomy_pause(request: InvocationRequest) -> dict[str, Any]:
        return await _growth_autonomy_pause(request, service=service)

    async def _bound_growth_autonomy_resume(request: InvocationRequest) -> dict[str, Any]:
        return await _growth_autonomy_resume(request, service=service)

    async def _bound_growth_autonomy_tick(request: InvocationRequest) -> dict[str, Any]:
        return await _growth_autonomy_tick(request, service=service)

    async def _bound_growth_autonomy_train(request: InvocationRequest) -> dict[str, Any]:
        return await _growth_autonomy_train(request, service=service)

    async def _bound_growth_autonomy_self_study(request: InvocationRequest) -> dict[str, Any]:
        return await _growth_autonomy_self_study(request, service=service)

    for name, handler, capability, risk, approval in (
        ("consolidate", _bound_growth_consolidate, "memory:write", 2, False),
        ("record", _bound_growth_record, "memory:write", 2, False),
        ("autonomy_pause", _bound_growth_autonomy_pause, "memory:write", 2, False),
        ("autonomy_resume", _bound_growth_autonomy_resume, "memory:write", 2, False),
        ("autonomy_tick", _bound_growth_autonomy_tick, "memory:write", 2, False),
        ("autonomy_train", _bound_growth_autonomy_train, "model:train", 4, False),
        ("autonomy_self_study", _bound_growth_autonomy_self_study, "memory:write", 2, False),
    ):
        service.register(
            ActionManifest(
                action_type="growth",
                action_name=name,
                required_capabilities=(capability,),
                risk_level=risk,
                requires_approval=approval,
                idempotency_required=False,
                resource_scope="workspace" if name in {"record", "autonomy_train"} else "none",
                description=f"Growth network operation: {name}.",
            ),
            handler,
        )

    # Learning engine read/optimization actions.
    async def _bound_learning_patterns(request: InvocationRequest) -> dict[str, Any]:
        return await _learning_patterns(request, service=service)

    async def _bound_learning_optimize_prompts(request: InvocationRequest) -> dict[str, Any]:
        return await _learning_optimize_prompts(request, service=service)

    service.register(
        ActionManifest(
            action_type="learning",
            action_name="patterns",
            required_capabilities=("memory:read",),
            risk_level=1,
            requires_approval=False,
            idempotency_required=False,
            resource_scope="none",
            description="Analyze execution patterns for low-performing skills.",
        ),
        _bound_learning_patterns,
    )
    service.register(
        ActionManifest(
            action_type="learning",
            action_name="optimize_prompts",
            required_capabilities=("memory:write",),
            risk_level=2,
            requires_approval=False,
            idempotency_required=False,
            resource_scope="none",
            description="Suggest prompt improvements for an agent.",
        ),
        _bound_learning_optimize_prompts,
    )

    # Benchmark execution.
    async def _bound_benchmark_run(request: InvocationRequest) -> dict[str, Any]:
        return await _benchmark_run(request, service=service)

    service.register(
        ActionManifest(
            action_type="benchmark",
            action_name="run",
            required_capabilities=("memory:write",),
            risk_level=2,
            requires_approval=False,
            idempotency_required=False,
            resource_scope="workspace",
            description="Run a benchmark evaluation suite.",
        ),
        _bound_benchmark_run,
    )

    service.register(
        ActionManifest(
            action_type="patch",
            action_name="apply_batch",
            required_capabilities=("fs:write", "patch:apply"),
            risk_level=3,
            requires_approval=True,
            checkpoint_policy=CheckpointPolicy.REQUIRED,
            idempotency_required=True,
            resource_scope="workspace",
            description="Atomically apply a batch of workspace file patches.",
        ),
        lambda request: _patch_apply(request, service=service),
    )

    from synapse.api.development_teaching_actions import (
        register_development_teaching_actions,
    )

    register_development_teaching_actions(service)

    from synapse.api.settings_actions import register_settings_actions

    register_settings_actions(service)

    from synapse.api.ha_actions import register_ha_actions

    register_ha_actions(service)

    from synapse.api.integration_actions import register_integration_actions

    register_integration_actions(service)

    from synapse.api.checkpoint_actions import register_checkpoint_actions

    register_checkpoint_actions(service)

    from synapse.api.replication_actions import register_replication_actions

    register_replication_actions(service)

    from synapse.api.taskboard_actions import register_taskboard_actions

    register_taskboard_actions(service)

    from synapse.api.cognition_actions import register_cognition_actions

    register_cognition_actions(service)

    from synapse.api.learning_cycle_actions import register_learning_cycle_actions

    register_learning_cycle_actions(service)

    from synapse.api.task_feedback_actions import register_task_feedback_actions

    register_task_feedback_actions(service)

    from synapse.api.neural_core_actions import register_neural_core_actions

    register_neural_core_actions(service)

    from synapse.api.horizon_actions import register_horizon_actions

    register_horizon_actions(service)

    from synapse.api.core_development_actions import (
        register_core_development_actions,
    )

    register_core_development_actions(service)

    from synapse.api.agent_run_actions import register_agent_run_actions

    register_agent_run_actions(service)


def shipped_capabilities() -> tuple[str, ...]:
    """Capabilities required by the shipped manifests, for bootstrap seeding."""
    return DEFAULT_OPERATOR_CAPABILITIES
