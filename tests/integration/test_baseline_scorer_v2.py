"""Opt-in baseline measurement under the v2 mathematical scorer."""
from __future__ import annotations

import json
import os
from fractions import Fraction
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"
pytestmark = [pytest.mark.integration, pytest.mark.slow]

TASKS = []
for i in range(8):
    d = 13 + i
    a, b = 2 + i % 4, 3 + i % 5
    r = Fraction(a, d) + Fraction(b, d)
    TASKS.append((f"Найди сумму дробей {a}/{d} и {b}/{d}. Ответь дробью.", f"{r.numerator}/{r.denominator}"))


def test_baseline(tmp_path):
    if os.getenv("SYNAPSE_BASELINE_V2") != "1":
        pytest.skip("set SYNAPSE_BASELINE_V2=1 to measure the frozen baseline")
    from synapse.learning.autonomous import fraction_answer_match
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    try:
        provider = LocalTransformersProvider(_MODEL, device="cpu")
        outputs = []
        for prompt, expected in TASKS:
            text = provider._generate_sync(prompt, max_new_tokens=48)["content"]
            outputs.append({"expected": expected, "output": text[:160],
                            "hit": fraction_answer_match(text, expected)})
        del provider
        import gc
        gc.collect()
        clear_local_provider_cache()
    finally:
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
    hits = sum(int(o["hit"]) for o in outputs)
    report = {"baseline_correct": hits, "total": len(outputs), "outputs": outputs}
    path = os.getenv("SYNAPSE_BASELINE_EVIDENCE")
    if path:
        Path(path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert hits >= 0
