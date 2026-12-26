"""Opt-in real Qwen3-1.7B Windows CPU baseline with frozen decoding."""
from __future__ import annotations

import json
import os
import time
from fractions import Fraction
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def _families():
    families = {"different_denominators": [], "same_denominators": [],
                "word_problems": [], "error_detection": []}
    for i in range(8):
        d = 13 + i
        a, b = 2 + i % 4, 3 + i % 5
        r = Fraction(a, d) + Fraction(b, d)
        families["different_denominators"].append((
            f"Найди сумму дробей {a}/{d} и {b}/{d}. Ответь дробью.",
            f"{r.numerator}/{r.denominator}",
        ))
        den = 7 + i
        x, y = 1 + i % den, 2 + i % den
        rr = Fraction(x, den) + Fraction(y, den)
        families["same_denominators"].append((
            f"Вычисли: {x}/{den} + {y}/{den}. Ответь дробью.",
            f"{rr.numerator}/{rr.denominator}",
        ))
        total = Fraction(i + 1, 8) + Fraction(1, 8)
        families["word_problems"].append((
            f"У вас {i+1}/8 литра сока и вы добавили 1/8 литра. Сколько литров стало? Ответь дробью.",
            f"{total.numerator}/{total.denominator}",
        ))
        families["error_detection"].append((
            f"Ученик написал: {x}/{den} + {y}/{den} = {x+y}/{den+den}. Верно? Ответь: да или нет.",
            "нет",
        ))
    return families


def test_qwen3_cpu_baseline(tmp_path):
    path = os.getenv("SYNAPSE_QWEN3_PATH")
    if not path or not Path(path, "config.json").is_file():
        pytest.skip("set SYNAPSE_QWEN3_PATH to an approved, verified Qwen3 checkpoint")
    from synapse.learning.autonomous import fraction_answer_match
    from synapse.learning.comparison import freeze_comparison
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    protocol = freeze_comparison()
    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    report = {"model_path": path, "protocol": protocol.to_dict(), "families": {}}
    try:
        modes = tuple(
            item.strip() == "True"
            for item in os.getenv("SYNAPSE_QWEN3_MODES", "False,True").split(",")
            if item.strip()
        )
        for mode in modes:
            started = time.perf_counter()
            provider = LocalTransformersProvider(path, device="cpu")
            load_time = round(time.perf_counter() - started, 3)
            mode_results = {}
            for family, tasks in _families().items():
                hits = 0
                outputs = []
                for prompt, expected in tasks:
                    text = provider._generate_sync(
                        prompt,
                        max_new_tokens=256,
                        enable_thinking=mode,
                    )["content"]
                    hit = fraction_answer_match(text, expected)
                    hits += int(hit)
                    outputs.append({"expected": expected, "output": text[:200], "hit": hit})
                mode_results[family] = {"correct": hits, "total": len(tasks), "outputs": outputs}
            del provider
            import gc
            gc.collect()
            clear_local_provider_cache()
            report["families"][f"thinking={mode}"] = {
                "load_time_seconds": load_time, "results": mode_results,
            }
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
    path_out = os.getenv("SYNAPSE_QWEN3_BASELINE_EVIDENCE")
    if path_out:
        Path(path_out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert set(report["families"]) == {f"thinking={mode}" for mode in modes}
