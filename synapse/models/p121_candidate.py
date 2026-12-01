"""P1.21 read-only analysis: is Bonsai (Ternary-Bonsai-2.5-27B-GGUF) a local candidate?

Deliberately READ-ONLY: never downloads, never activates, never changes
production selection. Computes honest evidence about the candidate's
availability in the current environment.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION: str = "p121-candidate-v1"
HF_URL = "https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF"
MODEL_ID = "prism-ml/Ternary-Bonsai-2.5-27B-GGUF"
EXPECTED_SUFFIX = "GGUF"


def local_candidate_name() -> str:
    """Registry-local directory name style for the URL (replacing / with --)."""
    raw = MODEL_ID.replace("/", "--")
    if raw.endswith(EXPECTED_SUFFIX.upper()):
        return raw
    return raw


@dataclass(frozen=True)
class CandidateEvidence:
    model_id: str
    url: str
    expected_artifact_suffix: str
    local_artifact_found: bool
    local_artifact_path: str | None
    gguf_runtime_supported: bool
    ollama_available: bool | None
    production_selection_changed: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "url": self.url,
            "expected_artifact_suffix": self.expected_artifact_suffix,
            "local_artifact_found": self.local_artifact_found,
            "local_artifact_path": self.local_artifact_path,
            "gguf_runtime_supported": self.gguf_runtime_supported,
            "ollama_available": self.ollama_available,
            "production_selection_changed": self.production_selection_changed,
            "notes": self.notes,
            "protocol_version": PROTOCOL_VERSION,
        }


def gguf_runtime_supported() -> bool:
    """Does the registry formally accept a local .gguf artifact dir?"""
    from synapse.models.registry import ModelRegistry

    reg = ModelRegistry()
    path = reg.find_local_artifact(MODEL_ID)
    return path is not None


def ollama_probe_available(*, timeout: float = 1.5) -> bool | None:
    """True/False if the Ollama provider is present and responding, else None."""
    import asyncio
    from pathlib import Path
    from urllib.request import urlopen

    roots = [
        "http://localhost:11434/api/tags",
        "http://127.0.0.1:11434/api/tags",
    ]
    for root in roots:
        try:
            with urlopen(root, timeout=timeout) as resp:
                return resp.status == 200
        except Exception:
            continue
    return None


def analyze(*, registry_root: str | None = None) -> CandidateEvidence:
    """Compute read-only evidence; performs NO download or state change."""
    notes: list[str] = []
    from synapse.models.registry import ModelRegistry

    reg = ModelRegistry(root=registry_root) if registry_root else ModelRegistry()
    local_path = reg.find_local_artifact(MODEL_ID)
    found = local_path is not None
    if not found:
        notes.append(
            "No local .gguf artifact dir for this model found in the model root. "
            "Download would be a separate owner-approved P1.22 step."
        )
    return CandidateEvidence(
        model_id=MODEL_ID,
        url=HF_URL,
        expected_artifact_suffix=EXPECTED_SUFFIX,
        local_artifact_found=found,
        local_artifact_path=str(local_path) if local_path else None,
        gguf_runtime_supported=gguf_runtime_supported(),
        ollama_available=ollama_probe_available(),
        production_selection_changed=False,
        notes=notes,
    )


__all__ = [
    "EXPECTED_SUFFIX", "HF_URL", "MODEL_ID", "PROTOCOL_VERSION",
    "CandidateEvidence", "analyze", "gguf_runtime_supported",
    "local_candidate_name", "ollama_probe_available",
]
