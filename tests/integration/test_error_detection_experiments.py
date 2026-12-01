"""Opt-in real Qwen3 error-detection experiment: prompt, few-shot, balanced LoRA."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen--Qwen3-1.7B"
pytestmark = [pytest.mark.integration, pytest.mark.slow]


def _verdict(text: str):
    from synapse.api.coding import _unwrap_single_json_fence
    from synapse.learning.error_detection import parse_verdict

    return parse_verdict(_unwrap_single_json_fence(text))


def test_balanced_error_detection_experiment(tmp_path):
    if os.getenv("SYNAPSE_ERROR_EXPERIMENT") != "1":
        pytest.skip("set SYNAPSE_ERROR_EXPERIMENT=1 to run the real Qwen3 experiment")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("approved Qwen3 checkpoint not available")

    from synapse.learning.error_detection import (
        CONTRACT_VERSION, SCORER_VERSION, canonical_prompt, confusion,
        generate_balanced_corpus,
    )
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import CuratedSample, run_local_lora_training

    train = generate_balanced_corpus(count=20, seed=91)
    exam = generate_balanced_corpus(count=20, seed=307)
    assert len({item.content_hash for item in train} & {item.content_hash for item in exam}) == 0

    def evaluate(provider, *, few_shot: list | None = None):
        rows = []
        pairs = []
        for item in exam:
            prompt = canonical_prompt(item.prompt_task)
            if few_shot:
                shots = "\n\n".join(
                    f"Пример {i+1}:\n{canonical_prompt(s.prompt_task)}\n"
                    + json.dumps({"correct": s.correct,
                                  "predicted_result": s.correct_result,
                                  "error_type": s.error_type},
                                 ensure_ascii=False)
                    for i, s in enumerate(few_shot)
                )
                prompt = f"{shots}\n\nЗадача:\n{prompt}"
            text = provider._generate_sync(prompt, max_new_tokens=96,
                                           enable_thinking=False)["content"]
            verdict = _verdict(text)
            predicted = verdict.correct if verdict else None
            pairs.append((item.correct, bool(predicted)) if predicted is not None else (item.correct, False))
            rows.append({
                "task_id": item.sample_id, "expected": item.correct,
                "predicted": predicted, "raw": text[:300],
            })
        return {"metrics": confusion(pairs), "rows": rows}

    few_shot = [item for item in train[:2]] + [item for item in train if not item.correct][:2]
    samples = [
        CuratedSample(
            canonical_prompt(item.prompt_task),
            json.dumps({
                "correct": item.correct,
                "predicted_result": item.correct_result,
                "error_type": item.error_type,
                "explanation": item.explanation,
            }, ensure_ascii=False),
            "math", "first_party", "explicit_first_party", "train",
        )
        for item in train
    ]
    samples.append(CuratedSample("Столица России?", "Москва", "replay",
                                 "first_party", "explicit_first_party", "holdout"))

    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    report: dict[str, Any] = {"contract": CONTRACT_VERSION, "scorer": SCORER_VERSION}
    try:
        provider = LocalTransformersProvider(_MODEL, device="cpu")
        report["prompt_only"] = evaluate(provider)
        report["few_shot"] = evaluate(provider, few_shot=few_shot)
        del provider
        import gc
        gc.collect()
        clear_local_provider_cache()

        result = run_local_lora_training(
            base_model=str(_MODEL), workspace_root=tmp_path, samples=samples,
            steps=4, max_length=256, learning_rate=2e-4,
            require_gpu=False, adapter_name="balanced-error-detection",
            enable_thinking=False,
        )
        assert result["success"], result
        provider = LocalTransformersProvider(
            str(_MODEL), device="cpu", adapter_path=result["adapter_path"]
        )
        report["lora"] = evaluate(provider)
        del provider
        gc.collect()
        clear_local_provider_cache()
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)

    report["training"] = result["training"]
    report["adapter_path"] = result["adapter_path"]
    out = os.getenv("SYNAPSE_ERROR_EVIDENCE")
    if out:
        Path(out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert set(report) >= {"prompt_only", "few_shot", "lora", "training"}
