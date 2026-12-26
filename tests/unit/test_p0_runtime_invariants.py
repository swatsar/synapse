"""P0 runtime invariants: local-only routing, capability denial, approval binding.

Each test pins one guarantee that the production path previously violated:
- local-only mode never routes to a cloud model or a remote fallback;
- a denied capability is never auto-granted or bypassed by low risk;
- approval is bound to the exact immutable plan and replayed verbatim;
- high-risk cycles actually persist a checkpoint.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from synapse.config.settings import approval_risk_threshold, configured_default_model
from synapse.core.checkpoint import CheckpointManager
from synapse.core.determinism import DeterministicIDGenerator, DeterministicSeedManager
from synapse.core.orchestrator import CognitiveCycleResult, Orchestrator
from synapse.core.plan_integrity import (
    PlanIntegrityError,
    compute_plan_hash,
    verify_plan_hash,
)
from synapse.llm.gateway import RoutedLLM
from synapse.llm.omnirouter import LOCAL_PROVIDERS, LocalOnlyViolation, OmniRouter
from synapse.security.capability_manager import CapabilityManager
from synapse.skills.dynamic.registry import SkillRegistry


def _orchestrator(**overrides):
    defaults = dict(
        seed_manager=DeterministicSeedManager(),
        id_generator=DeterministicIDGenerator(),
    )
    defaults.update(overrides)
    return Orchestrator(**defaults)


class _DenyingSecurity:
    """Capability authority that always denies."""

    def __init__(self):
        self.capability_manager = MagicMock()
        self.calls = 0

    async def check_capabilities(self, **_kwargs):
        self.calls += 1
        return SimpleNamespace(approved=False, blocked_capabilities=["fs:write"])


class _GrantAfterTokenSecurity:
    """Old-style authority that would approve after a token is minted."""

    def __init__(self):
        self.capability_manager = MagicMock()
        self.capability_manager.register_token = self._register
        self.register_calls = 0

    def _register(self, *_args, **_kwargs):
        self.register_calls += 1

    async def check_capabilities(self, **_kwargs):
        approved = self.register_calls > 0
        return SimpleNamespace(
            approved=approved,
            blocked_capabilities=[] if approved else ["fs:write"],
        )


class _StaticPlanner:
    def __init__(self, steps=None, risk_level=1, capabilities=None):
        self._steps = steps or []
        self._risk = risk_level
        self._caps = capabilities or []
        self.called = 0

    async def create_plan(self, task, context=None):
        self.called += 1
        return SimpleNamespace(
            plan_id="static-plan",
            steps=self._steps,
            required_capabilities=self._caps,
            risk_level=self._risk,
            memory_context=[],
        )


class _ExplodingPlanner:
    async def create_plan(self, *_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("an approved plan must never be re-planned")


# ---------------------------------------------------------------------------
# Local-only routing
# ---------------------------------------------------------------------------


def test_local_only_rejects_explicit_cloud_model():
    router = OmniRouter()
    with pytest.raises(LocalOnlyViolation):
        router.route("write a function", {"model": "gpt-4o", "local_only": True})


def test_local_only_env_rejects_cloud_model(monkeypatch):
    monkeypatch.setenv("SYNAPSE_LOCAL_ONLY", "1")
    router = OmniRouter()
    with pytest.raises(LocalOnlyViolation):
        router.route("write a function", {"model": "claude-sonnet-5-5"})


def test_local_only_rejects_explicit_cloud_provider():
    router = OmniRouter()
    with pytest.raises(LocalOnlyViolation):
        router.route("task", {"provider": "openai", "local_only": True})


def test_local_only_env_forces_a_local_route_without_explicit_requirements(monkeypatch):
    monkeypatch.setenv("SYNAPSE_LOCAL_ONLY", "1")
    router = OmniRouter()

    decision = router.route("Write a Python function that sorts a list")

    assert decision.provider in LOCAL_PROVIDERS
    assert decision.tier.value == "local"
    assert decision.model == "llama3.2"


@pytest.mark.asyncio
async def test_local_only_execute_never_attempts_a_cloud_candidate(monkeypatch):
    router = OmniRouter()

    class _MustNotConstruct:
        def __init__(self, **_kwargs):  # pragma: no cover - must not run
            raise AssertionError("cloud provider constructed under local-only")

    monkeypatch.setattr("synapse.llm.provider.LiteLLMProvider", _MustNotConstruct)
    result = await router.execute(
        "Summarise the workspace",
        requirements={"local_only": True},
        refresh=False,
    )
    assert result["success"] is False
    assert result["provider_used"] is None
    attempted = {item["provider"] for item in result["attempts"]}
    assert attempted <= LOCAL_PROVIDERS


@pytest.mark.asyncio
async def test_local_only_disables_external_agent_cli():
    router = OmniRouter()
    result = await router.execute(
        "delegate to codex",
        requirements={"provider": "codex", "local_only": True},
        refresh=False,
    )
    assert result["success"] is False
    assert "local-only" in result["error"].lower()
    assert result["model_used"] is None


# ---------------------------------------------------------------------------
# Capability authorization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_security_check_does_not_auto_grant_blocked_capability():
    security = _GrantAfterTokenSecurity()
    orchestrator = _orchestrator(security_manager=security)
    result = await orchestrator._security_check({
        "goal": "write", "risk_level": 1,
        "required_capabilities": ["fs:write"], "steps": [],
    })
    assert result["approved"] is False
    assert result["blocked_capabilities"] == ["fs:write"]
    assert security.register_calls == 0


@pytest.mark.asyncio
async def test_low_risk_capability_denial_is_not_bypassed():
    security = _DenyingSecurity()
    planner = _StaticPlanner(
        steps=[], risk_level=1, capabilities=["fs:write"],
    )
    orchestrator = _orchestrator(security_manager=security, planner=planner)
    result = await orchestrator.execute_cycle({"type": "goal", "content": "write"})
    assert result.success is False
    assert result.error.startswith("Security check failed")
    assert result.security_result["approved"] is False


@pytest.mark.asyncio
async def test_approval_boolean_without_approval_id_is_not_accepted():
    planner = _StaticPlanner(risk_level=3, capabilities=[])
    orchestrator = _orchestrator(planner=planner)
    result = await orchestrator.execute_cycle({
        "type": "goal",
        "content": "high risk",
        "_approval_granted": True,
    })
    assert result.success is False
    assert result.error == "Human approval required"


# ---------------------------------------------------------------------------
# Immutable approved-plan replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approved_plan_is_replayed_without_replanning():
    seen: dict = {}

    async def recorder(ctx, **params):
        seen.update(params)
        return {"success": True, "content": "recorded"}

    capabilities = CapabilityManager()
    capabilities.grant("memory:read")
    registry = SkillRegistry(capability_manager=capabilities)
    registry.register_builtin(
        SimpleNamespace(
            name="recorder",
            version="1.0.0",
            description="",
            required_capabilities=["memory:read"],
            risk_level=1,
            trust_level="trusted",
            isolation_type="none",
            timeout_seconds=None,
        ),
        recorder,
    )
    plan = {
        "plan_id": "plan-1",
        "goal": "record exactly once",
        "risk_level": 1,
        "required_capabilities": ["memory:read"],
        "steps": [{
            "step_id": "step_1",
            "action": "record",
            "skill": "recorder",
            "params": {"marker": "approved-plan"},
            "required_capabilities": ["memory:read"],
            "risk_level": 1,
        }],
    }
    orchestrator = _orchestrator(
        planner=_ExplodingPlanner(), skill_registry=registry,
    )
    result = await orchestrator.execute_cycle({
        "type": "goal",
        "content": "record exactly once",
        "_approval_granted": True,
        "_approval_id": "approval-1",
        "_approved_plan": plan,
        "_approved_plan_hash": compute_plan_hash(plan),
    })
    assert result.success is True, result.error
    assert seen == {"marker": "approved-plan"}


@pytest.mark.asyncio
async def test_tampered_approved_plan_is_rejected():
    plan = {
        "plan_id": "plan-1", "goal": "g", "risk_level": 1,
        "required_capabilities": [], "steps": [],
    }
    orchestrator = _orchestrator(planner=_ExplodingPlanner())
    result = await orchestrator.execute_cycle({
        "type": "goal",
        "content": "g",
        "_approval_granted": True,
        "_approval_id": "approval-1",
        "_approved_plan": plan,
        "_approved_plan_hash": compute_plan_hash({**plan, "risk_level": 5}),
    })
    assert result.success is False
    assert "integrity" in result.error.lower()


def test_verify_plan_hash_detects_changes():
    plan = {"plan_id": "p", "goal": "g", "steps": []}
    expected = compute_plan_hash(plan)
    assert verify_plan_hash(plan, expected) == expected
    with pytest.raises(PlanIntegrityError):
        verify_plan_hash({**plan, "goal": "changed"}, expected)
    with pytest.raises(PlanIntegrityError):
        verify_plan_hash(plan, None)


# ---------------------------------------------------------------------------
# Checkpoints and the LLM gateway
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_high_risk_cycle_persists_a_checkpoint():
    manager = CheckpointManager()
    orchestrator = _orchestrator(checkpoint_manager=manager)
    plan = {
        "plan_id": "risk-plan", "goal": "high risk", "steps": [],
        "required_capabilities": [], "risk_level": 3,
    }
    checkpoint_id = await orchestrator._create_checkpoint(
        {"_task_id": "task-1", "_run_id": "run-1"}, plan,
    )
    stored = manager.get_checkpoint(uuid.UUID(checkpoint_id))
    assert stored is not None
    assert stored.agent_id == "orchestrator"
    assert stored.session_id == "risk-plan"
    assert stored.task_id == "task-1"
    assert stored.run_id == "run-1"
    assert stored.verify_integrity() is True


def test_cycle_result_exposes_the_checkpoint_id():
    result = CognitiveCycleResult(success=True, checkpoint_id="checkpoint-1")

    assert result.to_dict()["checkpoint_id"] == "checkpoint-1"


@pytest.mark.asyncio
async def test_failed_checkpoint_write_reports_no_checkpoint_id():
    """A rejected durable write must not surface an id that was never stored."""

    class _RejectingStore:
        def save(self, *_args, **_kwargs):
            raise OSError("disk full")

        def load(self, _checkpoint_id):
            return None

        def delete(self, _checkpoint_id):
            return False

    manager = CheckpointManager(store=_RejectingStore())
    orchestrator = _orchestrator(checkpoint_manager=manager)
    plan = {
        "plan_id": "risk-plan", "goal": "high risk", "steps": [],
        "required_capabilities": [], "risk_level": 3,
    }

    checkpoint_id = await orchestrator._create_checkpoint({}, plan)

    assert checkpoint_id is None
    assert manager._checkpoints == {}


@pytest.mark.asyncio
async def test_checkpoint_without_a_manager_returns_no_id():
    orchestrator = _orchestrator(checkpoint_manager=None)

    assert await orchestrator._create_checkpoint({}, {"risk_level": 3}) is None


@pytest.mark.asyncio
async def test_routed_llm_is_local_only_and_normalises_response():
    calls: list[dict] = []

    class _Router:
        async def execute(self, **kwargs):
            calls.append(kwargs)
            return {
                "success": True,
                "content": "local answer",
                "model_used": "llama3.2",
                "provider_used": "ollama",
                "usage": {"total_tokens": 3},
            }

    llm = RoutedLLM(router=_Router(), purpose="planner")
    response = await llm.generate("plan this")
    assert calls[0]["requirements"]["local_only"] is True
    assert calls[0]["refresh"] is False
    assert response["content"] == "local answer"
    assert response["model"] == "llama3.2"
    assert response["provider"] == "ollama"


@pytest.mark.asyncio
async def test_routed_llm_raises_instead_of_faking_success():
    class _Router:
        async def execute(self, **_kwargs):
            return {"success": False, "error": "no local model"}

    llm = RoutedLLM(router=_Router())
    with pytest.raises(RuntimeError, match="no local model"):
        await llm.generate("plan this")


# ---------------------------------------------------------------------------
# Degradation quality and latency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_heuristic_fallback_preserves_request_payload():
    """A failed local model must not drop explicitly supplied step parameters."""

    class _UnavailableLLM:
        async def generate(self, _prompt):
            raise RuntimeError("no local model")

    from synapse.agents.planner import PlannerAgent

    planner = PlannerAgent(llm_provider=_UnavailableLLM())
    plan = await planner.create_plan(
        "Read a file",
        context={"perceived": {"metadata": {"path": "smoke.txt"}}},
    )
    assert plan.steps[0].skill == "read_file"
    assert plan.steps[0].params["path"] == "smoke.txt"


def test_approval_threshold_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("SYNAPSE_APPROVAL_RISK_THRESHOLD", "4")
    assert approval_risk_threshold() == 4
    monkeypatch.setenv("SYNAPSE_APPROVAL_RISK_THRESHOLD", "99")
    assert approval_risk_threshold() == 5
    monkeypatch.setenv("SYNAPSE_APPROVAL_RISK_THRESHOLD", "not-a-number")
    assert approval_risk_threshold() == 3


@pytest.mark.asyncio
async def test_security_check_uses_the_configured_approval_threshold(monkeypatch):
    plan = {
        "goal": "risk four", "risk_level": 4,
        "required_capabilities": [], "steps": [],
    }
    orchestrator = _orchestrator()

    monkeypatch.setenv("SYNAPSE_APPROVAL_RISK_THRESHOLD", "5")
    allowed = await orchestrator._security_check(plan)
    assert allowed["requires_human_approval"] is False

    monkeypatch.setenv("SYNAPSE_APPROVAL_RISK_THRESHOLD", "4")
    gated = await orchestrator._security_check(plan)
    assert gated["requires_human_approval"] is True


def test_default_model_is_read_from_the_environment(monkeypatch):
    monkeypatch.delenv("SYNAPSE_DEFAULT_MODEL", raising=False)
    assert configured_default_model() == "claude-sonnet-5-5"
    monkeypatch.setenv("SYNAPSE_DEFAULT_MODEL", "llama3.2")
    assert configured_default_model() == "llama3.2"


@pytest.mark.asyncio
async def test_local_only_execute_fails_fast_without_a_local_runtime(monkeypatch):
    """Do not retry every Ollama fallback when the runtime is known to be down."""

    router = OmniRouter()
    probes = 0

    async def _unavailable(*, timeout: float = 2.0):
        nonlocal probes
        probes += 1
        router._availability["ollama"] = False
        router._ollama_models = set()
        return []

    class _MustNotConstruct:
        def __init__(self, **_kwargs):  # pragma: no cover - must not run
            raise AssertionError("provider attempted with no local runtime")

    monkeypatch.setattr(router, "_probe_ollama", _unavailable)
    monkeypatch.setattr("synapse.llm.provider.LiteLLMProvider", _MustNotConstruct)

    first = await router.execute(
        "Summarise the workspace",
        requirements={"local_only": True},
        refresh=False,
    )
    second = await router.execute(
        "Summarise the workspace",
        requirements={"local_only": True},
        refresh=False,
    )

    assert first["success"] is False
    assert first["attempts"] == []
    assert second["attempts"] == []
    assert "local" in first["error"].lower()
    # The readiness result is cached for the lifetime of one agent cycle.
    assert probes == 1
