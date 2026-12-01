"""Frozen, versioned comparison protocol for base-model upgrades.

Development, subject holdout, general retention and a protected final test are
kept separate. The final test is never used for hyperparameter selection.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any

from synapse.learning.autonomous import (
    SCORER_VERSION, different_denominator_exam, fraction_exam,
)

PROTOCOL_VERSION: str = "1.0"
COMPARISON_VERSION: str = "model-comparison-v1"


@dataclass(frozen=True)
class FrozenComparison:
    version: str
    scorer_version: str
    decoding: dict[str, Any]
    diagnostic_tasks: tuple[str, ...]
    subject_holdout_tasks: tuple[str, ...]
    general_retention_tasks: tuple[str, ...]
    protected_final_tasks: tuple[str, ...]
    digest: str
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def freeze_comparison() -> FrozenComparison:
    """Freeze task identities and decoding before any candidate is evaluated."""
    diagnostic = tuple(item.task_id for item in fraction_exam(count=8, seed=17))
    subject = tuple(item.task_id for item in different_denominator_exam(count=8, seed=211))
    general = tuple(f"general-{i:02d}" for i in range(8))
    final = tuple(f"final-{i:02d}" for i in range(8))
    decoding = {
        "max_new_tokens": 48, "do_sample": False,
        "temperature": None, "system_prompt_revision": "sp-v1",
        "thinking_policy": "non_thinking",
    }
    digest = hashlib.sha256(json.dumps({
        "version": COMPARISON_VERSION, "scorer_version": SCORER_VERSION,
        "decoding": decoding, "diagnostic": diagnostic, "subject": subject,
        "general": general, "final": final,
    }, sort_keys=True).encode("utf-8")).hexdigest()
    return FrozenComparison(
        version=COMPARISON_VERSION, scorer_version=SCORER_VERSION,
        decoding=decoding, diagnostic_tasks=diagnostic,
        subject_holdout_tasks=subject, general_retention_tasks=general,
        protected_final_tasks=final, digest=digest,
    )


__all__ = ["COMPARISON_VERSION", "FrozenComparison", "freeze_comparison"]
