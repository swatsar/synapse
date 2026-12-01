"""Opt-in bounded LoRA rerun with no target truncation."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen--Qwen3-1.7B"
pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_lora_without_truncation(tmp_path):
    if os.getenv("SYNAPSE_ERROR_LORA_FIX") != "1":
        pytest.skip("set SYNAPSE_ERROR_LORA_FIX=1 to rerun the bounded LoRA arm")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("checkpoint unavailable")
    from synapse.learning.error_detection import (
        canonical_prompt, confusion, generate_balanced_corpus,
    )
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import CuratedSample, run_local_lora_training
    from synapse.api.coding import _unwrap_single_json_fence
    from synapse.learning.error_detection import parse_verdict

    train = generate_balanced_corpus(count=20, seed=91)
    exam = generate_balanced_corpus(count=20, seed=307)
    samples = [
        CuratedSample(
            canonical_prompt(item.prompt_task),
            json.dumps({
                "correct": item.correct, "predicted_result": item.correct_result,
                "error_type": item.error_type, "explanation": item.explanation,
            }, ensure_ascii=False, separators=(",", ":")),
            "math", "first_party", "explicit_first_party", "train",
        )
        for item in train
    ]
    samples.append(CuratedSample("Столица России?", "Москва", "replay",
                                 "first_party", "explicit_first_party", "holdout"))
    result = run_local_lora_training(
        base_model=str(_MODEL), workspace_root=tmp_path, samples=samples,
        steps=4, max_length=768, learning_rate=2e-4,
        require_gpu=False, adapter_name="error-detection-no-trunc",
        enable_thinking=False,
    )
    assert result["success"], result
    diagnostics = result["training"]["diagnostics"]

    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    try:
        provider = LocalTransformersProvider(
            str(_MODEL), device="cpu", adapter_path=result["adapter_path"]
        )
        pairs = []
        rows = []
        for item in exam:
            text = provider._generate_sync(
                canonical_prompt(item.prompt_task), max_new_tokens=96,
                enable_thinking=False,
            )["content"]
            verdict = parse_verdict(_unwrap_single_json_fence(text))
            pred = verdict.correct if verdict else False
            pairs.append((item.correct, bool(pred)))
            rows.append({"expected": item.correct, "predicted": pred, "raw": text[:300]})
        del provider
        import gc
        gc.collect()
        clear_local_provider_cache()
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
    report = {
        "metrics": confusion(pairs), "rows": rows, "diagnostics": diagnostics,
        "adapter_path": result["adapter_path"],
    }
    out = os.getenv("SYNAPSE_ERROR_LORA_FIX_EVIDENCE")
    if out:
        Path(out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert report["metrics"]["n"] == 20
