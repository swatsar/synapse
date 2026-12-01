"""Approval-gated base-model upgrade proposals.

No checkpoint is downloaded or registered until an owner approves the exact
proposal through InvocationService. Metadata below was read from the official
Hugging Face model API, not guessed.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"
QWEN3_REPO: str = "Qwen/Qwen3-1.7B"
QWEN3_REVISION: str = "70d244cc86ccca08cf5af4e1e306ecf908b1ad5e"
QWEN3_LICENSE: str = "apache-2.0"
QWEN3_DOWNLOAD_BYTES: int = 4_074_938_246
QWEN3_WEIGHT_BYTES: int = 4_063_517_592
QWEN3_PARAMETERS: int = 2_031_739_904
QWEN3_ARCHITECTURE: str = "Qwen3ForCausalLM"
QWEN3_METADATA_URL: str = "https://huggingface.co/api/models/Qwen/Qwen3-1.7B"
QWEN3_TREE_URL: str = "https://huggingface.co/api/models/Qwen/Qwen3-1.7B/tree/main"
QWEN3_SHARDS: tuple[dict[str, Any], ...] = (
    {"path": "model-00001-of-00002.safetensors", "bytes": 3_441_185_608,
     "sha256": "169ad53ec313c3a34b06c0809216e4fc072cce444a5d4ff2b59690d064130ed5"},
    {"path": "model-00002-of-00002.safetensors", "bytes": 622_329_984,
     "sha256": "912becff8d60672aa8628ef08c05898d9adf17c2ad4ae3caf99b065622fdeff9"},
)


@dataclass(frozen=True)
class ModelUpgradeProposal:
    proposal_id: str
    model_id: str
    repo: str
    revision: str
    license: str
    architecture: str
    parameter_count: int
    download_bytes: int
    weight_bytes: int
    shards: tuple[dict[str, Any], ...]
    available_ram_gb: float
    free_disk_gb: int
    estimated_inference_ram_gb: float
    estimated_training_ram_gb: float
    capabilities: tuple[str, ...]
    risks: tuple[str, ...]
    status: str
    metadata_sources: tuple[str, ...]
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["shards"] = list(self.shards)
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def _resource_snapshot(root: Path) -> tuple[float, int]:
    import psutil

    ram = round(psutil.virtual_memory().available / 2**30, 2)
    disk = int(shutil.disk_usage(root).free / 2**30)
    return ram, disk


def build_qwen3_proposal(workspace_root: str | Path) -> ModelUpgradeProposal:
    root = Path(workspace_root).expanduser().resolve()
    ram, disk = _resource_snapshot(root)
    risks = (
        "Qwen3 architecture differs from Qwen2.5; Qwen2.5 LoRA adapters are NOT compatible.",
        "Thinking mode changes output format and resource use; default to non-thinking for short answers.",
        "CPU training of 1.7B is materially slower than 0.5B; bounded steps only.",
        "Download requires explicit owner approval; no download is performed by proposal creation.",
    )
    return ModelUpgradeProposal(
        proposal_id="upgrade-qwen3-1.7b-" + QWEN3_REVISION[:12],
        model_id=QWEN3_REPO, repo=QWEN3_REPO, revision=QWEN3_REVISION,
        license=QWEN3_LICENSE, architecture=QWEN3_ARCHITECTURE,
        parameter_count=QWEN3_PARAMETERS, download_bytes=QWEN3_DOWNLOAD_BYTES,
        weight_bytes=QWEN3_WEIGHT_BYTES, shards=QWEN3_SHARDS,
        available_ram_gb=ram, free_disk_gb=disk,
        estimated_inference_ram_gb=round(QWEN3_WEIGHT_BYTES / 2**30 * 1.2, 2),
        estimated_training_ram_gb=round(QWEN3_WEIGHT_BYTES / 2**30 * 3.0, 2),
        capabilities=("model:download", "model:train", "network:http"),
        risks=risks, status="awaiting_owner_approval",
        metadata_sources=(QWEN3_METADATA_URL, QWEN3_TREE_URL),
    )


@dataclass(frozen=True)
class ThinkingModePolicy:
    """Qwen3 thinking/non-thinking handling; off by default for short answers."""

    mode: str = "non_thinking"
    supports_thinking: bool = True

    def template_kwargs(self) -> dict[str, Any]:
        if not self.supports_thinking:
            return {}
        return {"enable_thinking": self.mode == "thinking"}

    def generation_budget(self, *, thinking_tokens: int = 512, answer_tokens: int = 96) -> int:
        return thinking_tokens + answer_tokens if self.mode == "thinking" else answer_tokens


def render_chat(tokenizer: Any, messages: list[dict[str, Any]], *, policy: ThinkingModePolicy) -> Any:
    """Apply chat template with an explicit, frozen thinking mode."""
    kwargs = policy.template_kwargs()
    try:
        return tokenizer.apply_chat_template(messages, **kwargs)
    except TypeError:
        # Older tokenizers do not accept enable_thinking; record no support.
        return tokenizer.apply_chat_template(messages)


__all__ = [
    "PROTOCOL_VERSION", "QWEN3_ARCHITECTURE", "QWEN3_DOWNLOAD_BYTES",
    "QWEN3_LICENSE", "QWEN3_METADATA_URL", "QWEN3_PARAMETERS", "QWEN3_REPO",
    "QWEN3_REVISION", "QWEN3_SHARDS", "QWEN3_TREE_URL", "QWEN3_WEIGHT_BYTES",
    "ModelUpgradeProposal", "ThinkingModePolicy", "build_qwen3_proposal",
    "render_chat",
]
