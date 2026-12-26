"""LLM gateway used by planner, critic and developer agents.

``RoutedLLM`` adapts :class:`synapse.llm.omnirouter.OmniRouter` to the small
``generate(prompt) -> {content, model, provider, usage}`` contract that the
agents already understand. This is the single path from an agent to a model:
there is no separate ``LiteLLMProvider`` wiring that could bypass routing.

Planner/critic/developer traffic is local-only by default. A cloud provider
must never be used to plan, critique or embed Synapse's own execution, even
when an API key happens to be configured.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION: str = "1.0"


@dataclass(slots=True)
class RoutedLLM:
    """Route agent prompts through ``OmniRouter`` and normalise the response."""

    router: Any
    purpose: str = "general"
    local_only: bool = True
    # Availability probing is intentionally off by default: an agent prompt is
    # on the hot path and a failed probe must degrade to heuristics quickly.
    probe: bool = False

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        if self.router is None:
            raise RuntimeError("No model router is configured")

        requirements: dict[str, Any] = {
            "local_only": True,
            "domain": "local_privacy",
        }
        if not self.local_only:
            requirements = {}

        result = await self.router.execute(
            task_description=f"synapse:{self.purpose}",
            prompt=prompt,
            requirements=requirements,
            refresh=self.probe,
            **kwargs,
        )
        if not result.get("success"):
            raise RuntimeError(
                result.get("error")
                or f"Model routing failed for {self.purpose}"
            )

        return {
            "content": result.get("content", ""),
            "model": result.get("model_used"),
            "provider": result.get("provider_used"),
            "usage": result.get("usage") or {},
            "route_decision": result.get("route_decision"),
            "protocol_version": PROTOCOL_VERSION,
        }

    async def complete(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        """Uniform provider-interface alias for :meth:`generate`."""
        return await self.generate(prompt, **kwargs)
