"""Nested execution must not escalate capabilities.

Pinned invariants:

- a delegation context (including one built from an LLM plan) cannot mint a
  capability the authoritative manager does not grant;
- revoking a manager grant wins over a context that still lists it;
- a non-empty context list still restricts what an otherwise-granted manager
  may do;
- the orchestrator cannot execute a high-risk leaf skill without its own
  capability grant and its own approval decision, regardless of a low-risk
  task wrapper.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from synapse.core.models import ExecutionContext, SkillManifest
from synapse.core.orchestrator import Orchestrator
from synapse.core.determinism import DeterministicIDGenerator, DeterministicSeedManager
from synapse.security.capability_manager import CapabilityManager
from synapse.skills.dynamic.registry import SkillRegistry


def _context(capabilities):
    return ExecutionContext(
        session_id="nested-test",
        agent_id="orchestrator",
        trace_id="nested-test",
        capabilities=list(capabilities),
    )


def _orchestrator(**overrides):
    defaults = dict(
        seed_manager=DeterministicSeedManager(),
        id_generator=DeterministicIDGenerator(),
    )
    defaults.update(overrides)
    return Orchestrator(**defaults)


class _PlannerStep:
    def __init__(self, data):
        self._data = data

    def to_dict(self):
        return dict(self._data)


class _StaticPlanner:
    def __init__(self, plan):
        self._plan = plan
        self.called = 0

    async def create_plan(self, *_args, **_kwargs):
        self.called += 1
        data = dict(self._plan)
        data["steps"] = [_PlannerStep(step) for step in data.get("steps", [])]
        data.setdefault("memory_context", [])
        return SimpleNamespace(**data)


# ---------------------------------------------------------------------------
# Capability source intersection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_cannot_self_grant_an_ungranted_capability():
    """A plan/delegation capability list is a restriction, never a grant."""
    manager = CapabilityManager()  # no grants at all
    context = _context(["shell:execute"])

    assert await manager.check_capability(context, "shell:execute") is False


@pytest.mark.asyncio
async def test_revocation_wins_over_a_context_that_still_lists_the_capability():
    manager = CapabilityManager()
    manager.grant("device:control")
    context = _context(["device:control"])

    assert await manager.check_capability(context, "device:control") is True

    manager.revoke("device:control")

    assert await manager.check_capability(context, "device:control") is False


@pytest.mark.asyncio
async def test_context_restriction_still_applies_after_a_manager_grant():
    """The manager grant is necessary but does not widen the delegation."""
    manager = CapabilityManager()
    manager.grant("fs:write")
    manager.grant("fs:read")
    context = _context(["fs:read"])

    assert await manager.check_capability(context, "fs:read") is True
    assert await manager.check_capability(context, "fs:write") is False


@pytest.mark.asyncio
async def test_manager_grant_applies_when_context_has_no_restriction():
    manager = CapabilityManager()
    manager.grant("memory:read")

    assert await manager.check_capability(_context([]), "memory:read") is True


# ---------------------------------------------------------------------------
# Orchestrator leaf execution
# ---------------------------------------------------------------------------


def _registry(manager: CapabilityManager, manifest: SkillManifest, handler):
    registry = SkillRegistry(capability_manager=manager)
    registry.register_builtin(manifest, handler)
    return registry


@pytest.mark.asyncio
async def test_orchestrator_plan_capability_cannot_authorize_a_leaf_skill():
    """`task:execute` never implies `fs:write` for a nested skill."""
    manager = CapabilityManager()
    manager.grant("memory:read")  # deliberately no fs:write
    called = {"count": 0}

    async def writer(_context, **_params):
        called["count"] += 1
        return {"success": True, "content": "written"}

    registry = _registry(
        manager,
        SkillManifest(
            name="write_file",
            description="writes a file",
            required_capabilities=["fs:write"],
            risk_level=2,
            trust_level="trusted",
        ),
        writer,
    )
    orchestrator = _orchestrator(skill_registry=registry)
    plan = {
        "plan_id": "nested-plan",
        "goal": "rewrite a file",
        "risk_level": 1,
        "required_capabilities": ["fs:write"],
        "steps": [
            {
                "step_id": "step_1",
                "action": "write",
                "skill": "write_file",
                "params": {"path": "demo.txt", "content": "x"},
                "required_capabilities": ["fs:write"],
                "risk_level": 1,
            }
        ],
    }

    result = await orchestrator._act(plan)

    assert result["success"] is False
    assert called["count"] == 0
    assert "fs:write" in str(result["errors"])


@pytest.mark.asyncio
async def test_orchestrator_executes_a_leaf_skill_only_with_both_grants():
    manager = CapabilityManager()
    manager.grant("fs:write")
    called = {"count": 0}

    async def writer(_context, **_params):
        called["count"] += 1
        return {"success": True, "content": "written"}

    registry = _registry(
        manager,
        SkillManifest(
            name="write_file",
            description="writes a file",
            required_capabilities=["fs:write"],
            risk_level=2,
            trust_level="trusted",
            isolation_type="none",
        ),
        writer,
    )
    orchestrator = _orchestrator(skill_registry=registry)
    plan = {
        "plan_id": "nested-plan",
        "goal": "rewrite a file",
        "risk_level": 1,
        "required_capabilities": ["fs:write"],
        "steps": [
            {
                "step_id": "step_1",
                "action": "write",
                "skill": "write_file",
                "params": {"path": "demo.txt", "content": "x"},
                "required_capabilities": ["fs:write"],
                "risk_level": 1,
            }
        ],
    }

    result = await orchestrator._act(plan)

    assert result["success"] is True, result["errors"]
    assert called["count"] == 1


@pytest.mark.asyncio
async def test_low_risk_task_with_a_high_risk_leaf_requires_approval():
    """The task wrapper's risk cannot hide a high-risk named skill."""
    manager = CapabilityManager()
    manager.grant("os:process")

    async def dangerous(_context, **_params):
        return {"success": True}

    registry = _registry(
        manager,
        SkillManifest(
            name="shell_exec",
            description="spawns a process",
            required_capabilities=["os:process"],
            risk_level=3,
            trust_level="trusted",
        ),
        dangerous,
    )
    plan = {
        "plan_id": "low-risk-wrapper",
        "goal": "look harmless",
        "risk_level": 1,
        "required_capabilities": [],
        "steps": [
            {
                "step_id": "step_1",
                "action": "run",
                "skill": "shell_exec",
                "params": {"command": "true"},
                "required_capabilities": [],
                "risk_level": 1,
            }
        ],
    }
    planner = _StaticPlanner(plan)
    orchestrator = _orchestrator(planner=planner, skill_registry=registry)

    result = await orchestrator.execute_cycle({"type": "goal", "content": "look harmless"})

    assert result.success is False
    assert result.error == "Human approval required"
    assert result.security_result["effective_risk_level"] == 3
    assert result.security_result["requires_human_approval"] is True


@pytest.mark.asyncio
async def test_high_risk_leaf_without_approval_is_blocked_by_the_guard():
    """Even if plan-level risk were wrong, the leaf guard itself demands consent."""
    manager = CapabilityManager()
    manager.grant("os:process")
    called = {"count": 0}

    async def dangerous(_context, **_params):
        called["count"] += 1
        return {"success": True}

    registry = _registry(
        manager,
        SkillManifest(
            name="shell_exec",
            description="spawns a process",
            required_capabilities=["os:process"],
            risk_level=3,
            trust_level="trusted",
        ),
        dangerous,
    )
    context = _context(["os:process"])

    with pytest.raises(PermissionError, match="approval"):
        await registry.execute("shell_exec", context=context, command="true")

    assert called["count"] == 0
