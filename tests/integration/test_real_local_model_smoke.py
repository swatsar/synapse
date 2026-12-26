"""Opt-in REAL CPU inference smoke test.

CI uses deterministic fakes. This test is skipped unless the operator sets
``SYNAPSE_REAL_MODEL_SMOKE=1`` and the downloaded checkpoint exists. When it
runs it loads real fp32 weights on CPU, generates tokens and checks the
provider reports real device/token metadata. It never fabricate a result.
"""
import os
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CHECKPOINT = _REPO_ROOT / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"


@pytest.mark.asyncio
async def test_real_checkpoint_generates_on_cpu(monkeypatch):
    if os.getenv("SYNAPSE_REAL_MODEL_SMOKE") != "1":
        pytest.skip("set SYNAPSE_REAL_MODEL_SMOKE=1 to run real CPU inference")
    if not (_CHECKPOINT / "config.json").is_file() or not (_CHECKPOINT / "model.safetensors").is_file():
        pytest.skip("real local checkpoint is not downloaded on this machine")
    pytest.importorskip("torch")
    pytest.importorskip("transformers")

    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    # Test the base checkpoint itself; adapter selection is covered separately.
    monkeypatch.setenv("SYNAPSE_DISABLE_ADAPTERS", "1")
    clear_local_provider_cache()
    provider = LocalTransformersProvider(_CHECKPOINT, device="cpu")
    try:
        result = await provider.generate("Повтори ровно одно слово: Synapse", max_new_tokens=12)
    finally:
        clear_local_provider_cache()

    assert result["provider"] == "local_transformers"
    assert result["device"] == "cpu"
    assert isinstance(result["content"], str)
    assert result["usage"]["output_tokens"] > 0
    assert result["adapter_applied"] is False
    assert result["finish_reason"] in {"length", "stop"}
