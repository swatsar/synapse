"""Deterministic fake LLM provider for testing OmniRouter dispatch.

Implements the same contract as real providers (execute with task_description,
prompt, requirements, **params) and records every call for assertion.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class FakeLLMProvider:
    """A controllable LLM provider that records calls and returns canned results."""

    name: str = "fake"
    model: str = "fake-model"
    response_content: str = "fake response"
    should_fail: bool = False
    fail_error: str = "fake provider error"
    should_timeout: bool = False
    call_count: int = 0
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def execute(self, task_description: str = "", prompt: str | None = None,
                      requirements: dict[str, Any] | None = None, **params: Any) -> dict[str, Any]:
        self.call_count += 1
        record = {
            "provider": self.name,
            "model": self.model,
            "task_description": task_description,
            "prompt": prompt,
            "requirements": requirements,
            "params": dict(params),
        }
        self.calls.append(record)

        if self.should_timeout:
            import asyncio
            await asyncio.sleep(100)  # will be cancelled by timeout

        if self.should_fail:
            return {
                "success": False,
                "status": "failed",
                "error": self.fail_error,
                "provider_used": self.name,
                "model_used": self.model,
            }

        return {
            "success": True,
            "status": "completed",
            "content": self.response_content,
            "provider_used": self.name,
            "model_used": self.model,
            "attempts": [{"provider": self.name, "model": self.model, "success": True}],
        }

    def reset(self) -> None:
        self.call_count = 0
        self.calls.clear()
