"""Opt-in P1.18: no-training calibration of the frozen P1.16 adapter."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen--Qwen3-1.7B"
_ADAPTER = _REPO / ".synapse" / "models" / "p116-class-focused-frozen"
_EXAM = _REPO / ".synapse" / "models" / "p117_exam_sealed.json"
_P117 = _REPO / ".synapse" / "models" / "p117_exam_results.json"
pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_p118_calibration(tmp_path):
    if os.getenv("SYNAPSE_P118") != "1":
        pytest.skip("set SYNAPSE_P118=1 to run the no-training calibration diagnostic")
    if not (_ADAPTER / "adapter_config.json").is_file():
        pytest.skip("frozen adapter not available")

    from synapse.learning.error_detection import confusion, generate_balanced_corpus
    from synapse.learning.p116_contract import p116_prompt
    from synapse.learning.p117_exam import verify_sealed_exam
    from synapse.learning.p118_calibration import (
        PROTOCOL_VERSION, apply_threshold, balanced_accuracy_of,
        select_threshold, verdict_margin,
    )
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    sealed = verify_sealed_exam(_EXAM)
    cases = sealed["cases"]
    p117 = json.loads(_P117.read_text(encoding="utf-8"))
    generative = {r["case_id"]: r for r in p117["adapter_rows"]}

    # Calibration set: P1.14 development corpus, NEVER the sealed exam.
    dev = generate_balanced_corpus(count=20, seed=307)

    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    provider = LocalTransformersProvider(str(_MODEL), device="cpu", adapter_path=_ADAPTER)
    tokenizer, model = provider._load()

    dev_margins = []
    for item in dev:
        m = verdict_margin(
            model=model, tokenizer=tokenizer,
            prompt_text=p116_prompt(item.prompt_task),
        )
        dev_margins.append(m.margin)
    threshold = select_threshold(dev_margins, [x.correct for x in dev])

    exam_margins = {}
    for case in cases:
        m = verdict_margin(
            model=model, tokenizer=tokenizer,
            prompt_text=p116_prompt(case["expression"] + " = " + case["claimed_result"]),
        )
        exam_margins[case["case_id"]] = m

    del provider
    import gc
    gc.collect()
    clear_local_provider_cache()
    os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)

    calibrated = {
        cid: apply_threshold([m.margin], threshold)[0]
        for cid, m in exam_margins.items()
    }
    pairs_generative = [
        (c["correct"], generative[c["case_id"]]["predicted"]) for c in cases
    ]
    pairs_calibrated = [
        (c["correct"], calibrated[c["case_id"]]) for c in cases
    ]
    mg = confusion(pairs_generative)
    mc = confusion(pairs_calibrated)

    report = {
        "protocol": PROTOCOL_VERSION,
        "note": (
            "No training. Threshold selected only on 20 P1.14 development tasks "
            "(seed 307), applied to the sealed 80-task P1.17 exam."
        ),
        "calibration": {
            "n": len(dev),
            "balanced_accuracy_at_zero": round(
                balanced_accuracy_of(
                    [m > 0 for m in dev_margins], [x.correct for x in dev]
                ), 4
            ),
            "balanced_accuracy_at_threshold": round(
                balanced_accuracy_of(
                    apply_threshold(dev_margins, threshold), [x.correct for x in dev]
                ), 4
            ),
            "threshold": threshold,
            "margins": [round(m, 4) for m in dev_margins],
            "labels": [x.correct for x in dev],
        },
        "exam": {
            "dataset_sha256": sealed["dataset_sha256"],
            "n": len(cases),
        },
        "generative_adapter": mg,
        "calibrated_adapter": mc,
        "class_tokens": {
            "true": exam_margins[cases[0]["case_id"]].true_token_id,
            "false": exam_margins[cases[0]["case_id"]].false_token_id,
        },
        "margins": {cid: m.to_dict() for cid, m in exam_margins.items()},
        "learning_gain_verified": False,
        "adapter_activated": False,
        "training_performed": False,
    }
    out = os.getenv("SYNAPSE_P118_EVIDENCE")
    if out:
        Path(out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    assert len(exam_margins) == 80
    assert set(calibrated) == set(generative)
    assert report["class_tokens"]["true"] != report["class_tokens"]["false"]
