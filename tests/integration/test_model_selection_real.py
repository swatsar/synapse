"""Opt-in real benchmark among locally available base artifacts."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from synapse.learning.model_selection import (
    benchmark_candidate, discover_candidates, recommend,
)

_REPO = Path(__file__).resolve().parents[2]
pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_real_local_model_selection(tmp_path):
    if os.getenv("SYNAPSE_MODEL_SELECT") != "1":
        pytest.skip("set SYNAPSE_MODEL_SELECT=1 to run real local model selection")
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    candidates = [
        item for item in discover_candidates(_REPO)
        if item.available
    ]
    assert candidates
    scores = []
    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    try:
        for candidate in candidates:
            provider = LocalTransformersProvider(candidate.path, device="cpu")
            score = benchmark_candidate(candidate, generate=provider._generate_sync)
            scores.append(score)
            del provider
            import gc
            gc.collect()
            clear_local_provider_cache()
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
    decision = recommend(candidates, scores)
    assert decision["status"] == "benchmarked"
    assert decision["recommended"] in {item.model_id for item in candidates}
