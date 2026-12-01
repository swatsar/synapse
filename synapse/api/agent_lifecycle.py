"""Durable, honest lifecycle state for embedded agent components.

The shipped components (planner, critic, developer, guardian) run inside the
shared orchestrator process; there is no separate worker to spawn. ``start``
therefore never claims that a process was created. It verifies that a concrete
implementation with the expected entry point exists, records that evidence and
enables the component for subsequent orchestrator cycles. ``stop`` disables it.
All transitions are persisted and audited.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from synapse.observability.logger import audit

PROTOCOL_VERSION: str = "1.0"

# The entry point that must actually exist before we report a component as
# started. A missing implementation is a real denial, never a fake success.
_REQUIRED_METHODS = {
    "planner": "create_plan",
    "critic": "evaluate",
    "developer": "execute",
    "guardian": "check_capabilities",
}
_ACTIVE_STATUSES = frozenset({"started", "running", "embedded"})


class AgentLifecycleController:
    """Persisted state plus reconciliation with the live orchestrator."""

    def __init__(self, workspace_store: Any):
        self.store = workspace_store
        self._orchestrator: Any = None

    def bind_orchestrator(self, orchestrator: Any) -> None:
        self._orchestrator = orchestrator
        if orchestrator is not None:
            # The orchestrator reads lifecycle state before using a component.
            orchestrator.agent_lifecycle = self

    def _implementation(self, component_id: str) -> Any | None:
        runtime = self._orchestrator
        if runtime is None:
            return None
        if component_id == "planner":
            return getattr(runtime, "planner", None)
        if component_id == "critic":
            return getattr(runtime, "critic", None)
        if component_id == "developer":
            return getattr(getattr(runtime, "learning_engine", None), "developer", None)
        if component_id == "guardian":
            return getattr(runtime, "security_manager", None)
        return None

    def components(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for component_id, method in _REQUIRED_METHODS.items():
            impl = self._implementation(component_id)
            state = self.store.get_agent_component(component_id) or {}
            present = callable(getattr(impl, method, None))
            status = state.get("status") or ("embedded" if present else "unavailable")
            enabled = state.get("status") in _ACTIVE_STATUSES if state else True
            result[component_id] = {
                "id": component_id,
                "status": status,
                "registered": True,
                "enabled": enabled,
                "initialized": present,
                "running": present and enabled,
                "os_process_spawned": False,
                "implementation_present": present,
                "config": state.get("config", {}),
                "started_at": state.get("started_at"),
                "stopped_at": state.get("stopped_at"),
                "protocol_version": PROTOCOL_VERSION,
            }
        return result

    def is_enabled(self, component_id: str) -> bool:
        state = self.store.get_agent_component(component_id)
        if state is None:
            return True  # no lifecycle decision yet: existing behaviour
        return state.get("status") in _ACTIVE_STATUSES

    def start(self, component_id: str) -> dict[str, Any]:
        if component_id not in _REQUIRED_METHODS:
            return {"success": False, "error": "Unknown agent component"}
        method = _REQUIRED_METHODS[component_id]
        impl = self._implementation(component_id)
        if impl is None or not callable(getattr(impl, method, None)):
            audit(
                {
                    "event": "agent_start_failed",
                    "component_id": component_id,
                    "reason": "implementation_unavailable",
                    "protocol_version": PROTOCOL_VERSION,
                }
            )
            return {
                "success": False,
                "error": f"Component '{component_id}' has no live implementation with {method}()",
            }
        state = self.store.get_agent_component(component_id) or {}
        if state.get("status") in _ACTIVE_STATUSES:
            return {
                "success": True,
                "already_started": True,
                "state": state,
                "note": "Embedded component already enabled; no process was spawned",
            }
        updated = self.store.set_agent_component(
            component_id,
            "started",
            state.get("config", {}),
            started_at=datetime.now(UTC).isoformat(),
            stopped_at=None,
        )
        audit(
            {
                "event": "agent_started",
                "component_id": component_id,
                "evidence": method,
                "process_spawned": False,
                "protocol_version": PROTOCOL_VERSION,
            }
        )
        return {
            "success": True,
            "already_started": False,
            "state": updated,
            "evidence": method,
            "process_spawned": False,
        }

    def stop(self, component_id: str) -> dict[str, Any]:
        if component_id not in _REQUIRED_METHODS:
            return {"success": False, "error": "Unknown agent component"}
        state = self.store.get_agent_component(component_id) or {}
        if state.get("status") == "stopped" and state:
            return {"success": True, "already_stopped": True, "state": state}
        updated = self.store.set_agent_component(
            component_id,
            "stopped",
            state.get("config", {}),
            stopped_at=datetime.now(UTC).isoformat(),
        )
        audit(
            {
                "event": "agent_stopped",
                "component_id": component_id,
                "emergency": True,
                "protocol_version": PROTOCOL_VERSION,
            }
        )
        return {"success": True, "already_stopped": False, "state": updated}

    def update_config(
        self, component_id: str, config: dict[str, Any]
    ) -> dict[str, Any]:
        if component_id not in _REQUIRED_METHODS:
            return {"success": False, "error": "Unknown agent component"}
        allowed = {"max_retries", "timeout"}
        clean = {
            key: value
            for key, value in config.items()
            if key in allowed and isinstance(value, int) and value >= 0
        }
        if not clean:
            return {"success": False, "error": "No valid configuration keys supplied"}
        impl = self._implementation(component_id)
        applied = []
        for key, value in clean.items():
            if hasattr(impl, key):
                setattr(impl, key, value)
                applied.append(key)
        state = self.store.get_agent_component(component_id) or {}
        stored = self.store.set_agent_component(
            component_id, state.get("status", "embedded"), clean
        )
        audit(
            {
                "event": "agent_config_updated",
                "component_id": component_id,
                "keys": sorted(clean),
                "applied_to_runtime": sorted(applied),
                "protocol_version": PROTOCOL_VERSION,
            }
        )
        return {
            "success": True,
            "state": stored,
            "applied_to_runtime": sorted(applied),
            "note": "Keys not present on the live object are stored for the next runtime build",
        }
