"""Opt-in P1.19: 4-operation calibration split -> sealed exam threshold transfer."""
from __future__ import annotations

import json
import os
import statistics
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen--Qwen3-1.7B"
_ADAPTER = _REPO / ".synapse" / "models" / "p116-class-focused-frozen"
_SEALED = _REPO / ".synapse" / "models" / "p117_exam_sealed.json"
_P118 = _REPO / ".synapse" / "models" / "p118_calibration_evidence.json"
_P117 = _REPO / ".synapse" / "models" / "p117_exam_results.json"
pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_p119_threshold_transfer(tmp_path):
    if os.getenv("SYNAPSE_P119") != "1":
        pytest.skip("set SYNAPSE_P119=1 to run the calibration transfer diagnostic")
    if not (_ADAPTER / "adapter_config.json").is_file():
        pytest.skip("frozen adapter not available")

    from synapse.learning.error_detection import confusion
    from synapse.learning.p116_contract import p116_prompt
    from synapse.learning.p118_calibration import (
        apply_threshold, balanced_accuracy_of, select_threshold, verdict_margin,
    )
    from synapse.learning.p119_calibration_set import (
        PROTOCOL_VERSION, SEED, audit_independence, build_excluded_operands,
        generate_calibration_set,
    )
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    excluded = build_excluded_operands(_SEALED)
    cal_cases = generate_calibration_set(seed=SEED, excluded_operands=excluded)
    independence = audit_independence(cal_cases, exam_sealed_path=_SEALED)
    assert all(v == 0 for v in independence.values() if isinstance(v, int))

    # Compute margins ONLY on the new calibration split.
    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    provider = LocalTransformersProvider(str(_MODEL), device="cpu", adapter_path=_ADAPTER)
    tokenizer, model = provider._load()
    cal_margins = []
    for case in cal_cases:
        m = verdict_margin(
            model=model, tokenizer=tokenizer,
            prompt_text=p116_prompt(case.expression + " = " + case.claimed_result),
        )
        cal_margins.append(m.margin)
    del provider
    import gc
    gc.collect()
    clear_local_provider_cache()
    os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)

    threshold = select_threshold(cal_margins, [c.correct for c in cal_cases])
    cal_bal = balanced_accuracy_of(apply_threshold(cal_margins, threshold),
                                   [c.correct for c in cal_cases])

    # Reuse saved exam margins and generative verdicts: no new exam inference.
    p118 = json.loads(_P118.read_text(encoding="utf-8"))
    p117 = json.loads(_P117.read_text(encoding="utf-8"))
    exam_margins = {k: v["margin"] for k, v in p118["margins"].items()}
    labels = {r["case_id"]: r["reference"] for r in p117["adapter_rows"]}
    generative = {r["case_id"]: r["predicted"] for r in p117["adapter_rows"]}
    assert set(exam_margins) == set(labels) == set(generative)

    pairs_gen = [(labels[k], generative[k]) for k in sorted(labels)]
    pairs_cal = [
        (labels[k], apply_threshold([exam_margins[k]], threshold)[0])
        for k in sorted(labels)
    ]
    mg = confusion(pairs_gen)
    mc = confusion(pairs_cal)

    # Per-operation margin medians (descriptive only, no tuning).
    per_op = {}
    for op in ("add", "sub", "mul", "div"):
        ids = [k for k in labels if k.split("-")[1] == op]
        per_op[op] = {
            "false_margin_median": round(statistics.median(
                [exam_margins[k] for k in ids if not labels[k]]), 3),
            "true_margin_median": round(statistics.median(
                [exam_margins[k] for k in ids if labels[k]]), 3),
        }

    report = {
        "protocol": PROTOCOL_VERSION,
        "note": (
            "Threshold selected only on an independent 80-task 4-operation "
            "calibration split; applied unchanged to the sealed P1.17 exam. "
            "No training, no adapter change, no exam-based tuning."
        ),
        "calibration_set": {
            "seed": SEED, "n": len(cal_cases),
            "balance": {"correct": sum(c.correct for c in cal_cases),
                        "incorrect": sum(not c.correct for c in cal_cases)},
            "independence": independence,
            "margins": [round(m, 4) for m in cal_margins],
            "labels": [c.correct for c in cal_cases],
            "threshold": threshold,
            "balanced_accuracy": round(cal_bal, 4),
        },
        "exam": {"dataset_sha256": json.loads(_SEALED.read_text(encoding="utf-8"))["dataset_sha256"],
                 "n": len(labels)},
        "generative_adapter": mg,
        "calibrated_adapter": mc,
        "exam_per_operation_margin_medians": per_op,
        "prior_p118_threshold": p118["calibration"]["threshold"],
        "prior_p118_calibrated_balanced": p118["calibrated_adapter"]["balanced_accuracy"],
        "learning_gain_verified": False,
        "adapter_activated": False,
        "training_performed": False,
    }
    out = os.getenv("SYNAPSE_P119_EVIDENCE")
    if out:
        Path(out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    assert len(cal_cases) == 80
    assert len(exam_margins) == 80
