"""Opt-in real Qwen3 CPU LoRA trainability proof."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_qwen3_lora_trainability(tmp_path):
    model = os.getenv("SYNAPSE_QWEN3_PATH")
    if not model or not Path(model, "config.json").is_file():
        pytest.skip("set SYNAPSE_QWEN3_PATH to an approved, verified Qwen3 checkpoint")
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import CuratedSample, run_local_lora_training

    samples = [
        CuratedSample("Повтори: Synapse", "Synapse", "identity",
                      "first_party", "explicit_first_party", "train"),
        CuratedSample("2 + 2 = ?", "4", "math",
                      "first_party", "explicit_first_party", "train"),
        CuratedSample("Столица России?", "Москва", "general",
                      "first_party", "explicit_first_party", "holdout"),
    ]
    result = run_local_lora_training(
        base_model=model, workspace_root=tmp_path, samples=samples,
        steps=2, max_length=96, require_gpu=False,
        adapter_name="qwen3-trainability-proof", enable_thinking=False,
    )
    assert result["success"], result
    diagnostics = result["training"]["diagnostics"]
    assert diagnostics["format"] == "chat_template"
    assert diagnostics["supervised_tokens"] > 0
    assert diagnostics["grad_norms"] and max(diagnostics["grad_norms"]) > 0
    assert diagnostics["lora_delta_norms"][-1] > 0

    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    try:
        provider = LocalTransformersProvider(
            model, device="cpu", adapter_path=result["adapter_path"]
        )
        answer = provider._generate_sync("Повтори: Synapse", max_new_tokens=16,
                                         enable_thinking=False)
        del provider
        import gc
        gc.collect()
        clear_local_provider_cache()
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
    evidence = {
        "status": result["status"],
        "trainable_parameters": result["training"]["trainable_parameter_count"],
        "diagnostics": diagnostics,
        "adapter_path": result["adapter_path"],
        "reload_output": answer["content"],
    }
    out = os.getenv("SYNAPSE_QWEN3_TRAIN_EVIDENCE")
    if out:
        Path(out).write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    assert answer["adapter_applied"] is True
