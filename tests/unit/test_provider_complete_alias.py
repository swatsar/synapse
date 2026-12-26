"""A6: every model provider exposes ``generate`` and ``complete``.

``complete`` is an alias, never a second implementation: callers that used the
older ad-hoc name must hit exactly the same routing, safety checks and output
normalisation as ``generate``. The protocol adapter keeps its own
``(model, messages, base_url, api_key)`` signature because it is a wire
adapter, not a prompt-level provider.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from synapse.llm.gateway import RoutedLLM
from synapse.llm.local_model import LocalTransformersProvider
from synapse.llm.opencode_provider import OpenCodeCLIProvider
from synapse.llm.provider import LLMRouter, LiteLLMProvider
from synapse.llm.providers.adapters import ProtocolAdapter


@pytest.mark.asyncio
async def test_litellm_provider_complete_is_generate():
    provider = LiteLLMProvider("test", "test-model")
    provider.generate = AsyncMock(return_value={"content": "ok"})

    result = await provider.complete("hello", temperature=0.1)

    assert result == {"content": "ok"}
    provider.generate.assert_awaited_once_with("hello", temperature=0.1)


@pytest.mark.asyncio
async def test_llm_router_complete_is_generate():
    router = LLMRouter()
    router.generate = AsyncMock(return_value={"content": "routed"})

    result = await router.complete("hello", max_tokens=8)

    assert result == {"content": "routed"}
    router.generate.assert_awaited_once_with("hello", max_tokens=8)


@pytest.mark.asyncio
async def test_routed_llm_complete_uses_the_same_router_call():
    class FakeRouter:
        def __init__(self):
            self.calls: list[dict[str, Any]] = []

        async def execute(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "success": True,
                "content": "answer",
                "model_used": "local",
                "provider_used": "local_transformers",
            }

    router = FakeRouter()
    llm = RoutedLLM(router=router, purpose="planner")

    result = await llm.complete("plan this")

    assert result["content"] == "answer"
    assert result["provider"] == "local_transformers"
    assert len(router.calls) == 1
    assert router.calls[0]["task_description"] == "synapse:planner"
    assert router.calls[0]["prompt"] == "plan this"
    assert router.calls[0]["requirements"]["local_only"] is True


@pytest.mark.asyncio
async def test_local_transformers_complete_delegates(tmp_path):
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}", encoding="utf-8")
    provider = LocalTransformersProvider(model)
    provider.generate = AsyncMock(return_value={"content": "local"})

    result = await provider.complete("hello", max_new_tokens=4)

    assert result == {"content": "local"}
    provider.generate.assert_awaited_once_with("hello", max_new_tokens=4)


@pytest.mark.asyncio
async def test_opencode_complete_preserves_safety_kwargs():
    provider = OpenCodeCLIProvider("opencode/test")
    provider.generate = AsyncMock(return_value={"content": "cli"})

    result = await provider.complete("hello", selected_by_user=True, cancellable=True)

    assert result == {"content": "cli"}
    provider.generate.assert_awaited_once_with(
        "hello", selected_by_user=True, cancellable=True
    )


@pytest.mark.asyncio
async def test_protocol_adapter_complete_keeps_its_own_signature():
    calls: list[tuple[Any, ...]] = []

    class RecordingAdapter(ProtocolAdapter):
        async def test_connection(self, base_url, api_key, timeout=15.0):
            raise NotImplementedError

        async def discover_models(self, base_url, api_key, timeout=30.0):
            return []

        async def generate(self, model, messages, base_url, api_key, **kwargs):
            calls.append((model, messages, base_url, api_key, kwargs))
            return {"content": "wire"}

    adapter = RecordingAdapter()
    messages = [{"role": "user", "content": "hi"}]

    result = await adapter.complete(
        "model-id", messages, "https://example.test", "secret", timeout=3
    )

    assert result == {"content": "wire"}
    assert calls == [
        ("model-id", messages, "https://example.test", "secret", {"timeout": 3})
    ]
