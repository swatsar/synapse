from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from synapse.core.orchestrator import Orchestrator


@pytest.mark.asyncio
async def test_selected_opencode_uses_only_original_chat_and_requires_network_capability(monkeypatch):
    monkeypatch.setenv("SYNAPSE_ALLOW_SELECTED_OPENCODE", "1")
    skill = SimpleNamespace(manifest=SimpleNamespace(name="generic_executor", required_capabilities=["memory:read"]))
    registry = Mock()
    registry.get_active_skills.return_value = [skill]
    registry.execute = AsyncMock(return_value={"success": True, "content": "reply"})
    planner = Mock()
    planner.create_plan = AsyncMock()
    orchestrator = Orchestrator(Mock(), Mock(), skill_registry=registry, planner=planner)
    model = "opencode/test-free"
    text = "Say hello"
    plan = await orchestrator._plan({"content": text, "metadata": {"model": model}}, {})
    assert plan["required_capabilities"] == ["memory:read", "net:http"]
    assert plan["steps"][0]["params"] == {"task": text, "model": model}
    planner.create_plan.assert_not_called()

    plan["steps"][0]["params"]["_selected_opencode"] = True
    await orchestrator._act(plan)
    assert "_selected_opencode" not in registry.execute.await_args.kwargs
    await orchestrator._act(plan, selected_opencode=model)
    sent = registry.execute.await_args.kwargs
    assert sent["_selected_opencode"] is True
    assert sent["task"] == text


@pytest.mark.asyncio
async def test_preflight_describes_selected_open_code_without_allowing_general_cloud_routes(monkeypatch):
    from synapse.llm.omnirouter import CostTier, LocalOnlyViolation, ModelDescriptor, ModelTier, OmniRouter

    monkeypatch.setenv("SYNAPSE_LOCAL_ONLY", "1")
    monkeypatch.setenv("SYNAPSE_ALLOW_SELECTED_OPENCODE", "1")
    router = OmniRouter()
    model = "opencode/beam-free"
    router.catalog[model] = ModelDescriptor(
        id=model, display_name="OpenCode test", provider="opencode", tier=ModelTier.FAST,
        cost_tier=CostTier.FREE, context_window=4096, max_output=512, strengths=(), capabilities={},
    )
    monkeypatch.setattr(router, "ensure_fresh", AsyncMock())
    with pytest.raises(LocalOnlyViolation):
        router.route("Say hello", {"model": model})
    decision = await router.route_selected_opencode("Say hello", model)
    assert decision.provider == "opencode" and decision.model == model
    assert not decision.fallback_chain
    monkeypatch.delenv("SYNAPSE_ALLOW_SELECTED_OPENCODE")
    with pytest.raises(LocalOnlyViolation):
        await router.route_selected_opencode("Say hello", model)
