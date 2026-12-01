"""Opt-in real two-topic continual-learning experiment with numeric evidence."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def _samples(topic, count=10):
    from synapse.training.base_training import CuratedSample

    out = []
    for i in range(count):
        if topic == "A":
            left_num, left_den = 3 + i, 11 + i
            right_num, right_den = 5 + i, 13 + i
            prompt = f"Какая дробь больше: {left_num}/{left_den} или {right_num}/{right_den}? Ответь: первая или вторая."
            answer = "первая" if left_num / left_den > right_num / right_den else "вторая"
        else:
            d = 10 + i
            a, b = 1 + i, 2 + i
            from fractions import Fraction
            r = Fraction(a, d) + Fraction(b, d)
            prompt = f"Вычисли: {a}/{d} + {b}/{d}. Ответь дробью."
            answer = f"{r.numerator}/{r.denominator}"
        out.append(CuratedSample(
            prompt, answer, topic, "first_party", "explicit_first_party", "train"
        ))
    out.append(CuratedSample("Столица России?", "Москва", "replay", "first_party",
                             "explicit_first_party", "holdout"))
    return out


def _exam(topic):
    from synapse.learning.autonomous import CompetencyTask

    tasks = []
    for i in range(8):
        if topic == "A":
            a, b = 3 + i, 4 + (i % 3)
            prompt = f"Сравни {a}/{a+2} и {b}/{b+5}. Ответь: первая или вторая."
            expected = "первая" if a/(a+2) > b/(b+5) else "вторая"
        else:
            d = 7 + i
            a, b = 2 + i % 4, 3 + i % 5
            from fractions import Fraction
            r = Fraction(a, d) + Fraction(b, d)
            prompt = f"Найди сумму {a}/{d} и {b}/{d}. Ответь дробью."
            expected = f"{r.numerator}/{r.denominator}"
        tasks.append(CompetencyTask(f"{topic}-exam-{i}", topic, prompt, expected, "sealed"))
    return tasks


def test_two_topic_continual_learning(tmp_path):
    if os.getenv("SYNAPSE_TWO_TOPIC") != "1":
        pytest.skip("set SYNAPSE_TWO_TOPIC=1 to run the real two-topic experiment")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("checkpoint unavailable")

    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.base_training import run_local_lora_training

    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    try:
        def measure(adapter=None):
            provider = LocalTransformersProvider(
                _MODEL, device="cpu", adapter_path=Path(adapter) if adapter else None
            )
            scores = {}
            try:
                for topic in ("A", "B"):
                    hits = 0
                    tasks = _exam(topic)
                    for task in tasks:
                        text = provider._generate_sync(task.prompt, max_new_tokens=16)["content"]
                        hits += int(task.expected in str(text).casefold())
                    scores[topic] = {"correct": hits, "total": len(tasks),
                                     "accuracy": round(hits / len(tasks), 3)}
            finally:
                del provider
                import gc
                gc.collect()
                clear_local_provider_cache()
            return scores

        baseline = measure()
        stage_a = run_local_lora_training(
            base_model=_MODEL, workspace_root=tmp_path,
            samples=_samples("A"), steps=1, max_length=96,
            require_gpu=False, adapter_name="topic-A-adapter",
        )
        assert stage_a["success"]
        after_a = measure(stage_a["adapter_path"])
        samples_b = _samples("B") + _samples("A")[:3]
        stage_b = run_local_lora_training(
            base_model=_MODEL, workspace_root=tmp_path,
            samples=samples_b, steps=1, max_length=96,
            require_gpu=False, adapter_name="topic-B-with-replay",
        )
        assert stage_b["success"]
        after_b = measure(stage_b["adapter_path"])
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)

    report = {
        "baseline": baseline,
        "after_topic_A": after_a,
        "after_topic_B_with_replay": after_b,
        "stage_A_hash": stage_a["training"]["adapter_path"],
        "stage_B_hash": stage_b["training"]["adapter_path"],
        "protocol_version": "1.0",
    }
    path = os.getenv("SYNAPSE_TWO_TOPIC_EVIDENCE")
    if path:
        Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert set(baseline) == {"A", "B"}
    assert set(after_b) == {"A", "B"}
