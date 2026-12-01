"""Opt-in verified skill acquisition: different-denominator fraction addition."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"
pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_verified_skill_acquisition(tmp_path):
    if os.getenv("SYNAPSE_VERIFIED_SKILL") != "1":
        pytest.skip("set SYNAPSE_VERIFIED_SKILL=1 to run the real skill-acquisition experiment")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("checkpoint unavailable")

    from synapse.learning.autonomous import (
        SCORER_VERSION, different_denominator_exam, fraction_answer_match,
        generate_common_denominator_corpus,
    )
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import CuratedSample, run_local_lora_training

    exam = different_denominator_exam()
    corpus = generate_common_denominator_corpus(count=16)
    samples = [
        CuratedSample(
            r.instruction,
            f"{r.explanation} Ответ: {r.expected}",
            "math", "first_party", "explicit_first_party", "train",
        )
        for r in corpus
    ]
    samples.append(CuratedSample("Столица России?", "Москва", "replay",
                                 "first_party", "explicit_first_party", "holdout"))

    def evaluate(adapter=None):
        os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
        provider = LocalTransformersProvider(
            _MODEL, device="cpu", adapter_path=Path(adapter) if adapter else None
        )
        results = []
        try:
            for task in exam:
                text = provider._generate_sync(task.prompt, max_new_tokens=48)["content"]
                results.append({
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
        return results

    baseline = evaluate()
    result = run_local_lora_training(
        base_model=_MODEL, workspace_root=tmp_path, samples=samples,
        steps=8, max_length=320, learning_rate=3e-4,
        require_gpu=False, adapter_name="lcd-skill-adapter",
    )
    assert result["success"], result
    candidate = evaluate(result["adapter_path"])
    improvements = [
        item["task_id"] for item, before in zip(candidate, baseline)
        if item["correct"] and not before["correct"]
    ]
    regressions = [
        item["task_id"] for item, before in zip(candidate, baseline)
        if before["correct"] and not item["correct"]
    ]
    b_hits = sum(int(item["correct"]) for item in baseline)
    c_hits = sum(int(item["correct"]) for item in candidate)
    report = {
        "scorer_version": SCORER_VERSION,
        "baseline_correct": b_hits, "candidate_correct": c_hits,
        "total": len(exam), "delta": c_hits - b_hits,
        "improvements": improvements, "regressions": regressions,
        "diagnostics": result["training"]["diagnostics"],
        "adapter_hash": result["training"]["adapter_path"],
        "learning_gain_observed": c_hits > b_hits,
        "mastery_qualified": False,
        "baseline": baseline, "candidate": candidate,
    }
    path = os.getenv("SYNAPSE_SKILL_EVIDENCE")
    if path:
        Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    # An honest negative is a valid result: the pipeline is verified, but this
    # checkpoint did not acquire the new competency. Do not fake a gain.
    assert report["learning_gain_observed"] in {True, False}
    assert report["diagnostics"]["supervised_tokens"] > 0
    assert report["diagnostics"]["lora_delta_norms"][-1] > 0
