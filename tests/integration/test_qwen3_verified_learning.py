"""Opt-in real Qwen3 Verified Learning Experiment on error detection."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_qwen3_verified_learning(tmp_path):
    model = os.getenv("SYNAPSE_QWEN3_PATH")
    if not model or not Path(model, "config.json").is_file():
        pytest.skip("set SYNAPSE_QWEN3_PATH to the approved Qwen3 checkpoint")
    from synapse.learning.autonomous import (
        SCORER_VERSION, error_detection_exam, fraction_answer_match,
        generate_error_detection_corpus,
    )
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import CuratedSample, run_local_lora_training

    exam = error_detection_exam()
    corpus = generate_error_detection_corpus(count=16)
    samples = [
        CuratedSample(
            r.instruction, f"{r.explanation} Ответ: {r.expected}",
            "math", "first_party", "explicit_first_party", "train",
        )
        for r in corpus
    ]
    samples.append(CuratedSample("Столица России?", "Москва", "replay",
                                 "first_party", "explicit_first_party", "holdout"))

    def evaluate(adapter=None):
        os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
        provider = LocalTransformersProvider(
            model, device="cpu", adapter_path=Path(adapter) if adapter else None
        )
        outputs = []
        try:
            for task in exam:
                text = provider._generate_sync(
                    task.prompt, max_new_tokens=96, enable_thinking=False
                )["content"]
                outputs.append({
                    "task_id": task.task_id, "expected": task.expected,
                    "output": text[:200],
                    "correct": fraction_answer_match(text, task.expected),
                })
        finally:
            del provider
            import gc
            gc.collect()
            clear_local_provider_cache()
            os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
        return outputs

    baseline = evaluate()
    result = run_local_lora_training(
        base_model=model, workspace_root=tmp_path, samples=samples,
        steps=8, max_length=160, learning_rate=3e-4,
        require_gpu=False, adapter_name="qwen3-error-detection",
        enable_thinking=False,
    )
    assert result["success"], result
    candidate = evaluate(result["adapter_path"])
    before = sum(int(o["correct"]) for o in baseline)
    after = sum(int(o["correct"]) for o in candidate)
    improvements = [
        a["task_id"] for a, b in zip(candidate, baseline)
        if a["correct"] and not b["correct"]
    ]
    regressions = [
        a["task_id"] for a, b in zip(candidate, baseline)
        if b["correct"] and not a["correct"]
    ]
    report = {
        "scorer_version": SCORER_VERSION,
        "baseline_correct": before, "candidate_correct": after,
        "total": len(exam), "improvements": improvements,
        "regressions": regressions,
        "learning_gain_observed": after > before,
        "mastery_qualified": False,
        "diagnostics": result["training"]["diagnostics"],
        "adapter_path": result["adapter_path"],
        "baseline": baseline, "candidate": candidate,
    }
    out = os.getenv("SYNAPSE_QWEN3_LEARN_EVIDENCE")
    if out:
        Path(out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert set(baseline[0]) >= {"expected", "output", "correct"}
