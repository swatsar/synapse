"""Run the P1.20 diagnostic using the verified P1.17 artifacts."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODELS = _REPO / ".synapse" / "models"
_MODEL = _MODELS / "Qwen--Qwen3-1.7B"
_ADAPTER = _MODELS / "p116-class-focused-frozen"
_SEALED = _MODELS / "p117_exam_sealed.json"
_FREEZE = _MODELS / "p117_candidate_freeze.json"
_P119 = _MODELS / "p119_threshold_transfer.json"
_P118 = _MODELS / "p118_calibration_evidence.json"
_P117 = _MODELS / "p117_exam_results.json"
_ACTIVE = _MODELS / "adapters" / "active.json"
pytestmark = [pytest.mark.integration, pytest.mark.slow]


def _digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def test_p120_stability():
    if os.getenv("SYNAPSE_P120") != "1":
        pytest.skip("set SYNAPSE_P120=1 to run the threshold stability diagnostic")

    from synapse.learning.error_detection import confusion
    from synapse.learning.p116_contract import p116_prompt
    from synapse.learning.p117_exam import verify_sealed_exam
    from synapse.learning.p118_calibration import (
        apply_threshold, balanced_accuracy_of, select_threshold, verdict_margin,
    )
    from synapse.learning.p120_stability import (
        PROTOCOL_VERSION, SEEDS, prepare_calibration_splits, stability_verdict,
        summarize_thresholds, verify_frozen_files,
    )
    from synapse.llm.local_model import LocalTransformersProvider
    from synapse.models.model_upgrade import QWEN3_REVISION
    from synapse.models.registry import ModelRegistry

    paths = (_FREEZE, _SEALED, _P117, _P118, _P119)
    inputs = {path.name: _digest(path) for path in paths}
    assert all(inputs.values()), f"missing P1.20 inputs: {[name for name, sha in inputs.items() if sha is None]}"
    frozen, p117, p118, p119 = [
        json.loads(path.read_text(encoding="utf-8")) for path in (_FREEZE, _P117, _P118, _P119)
    ]
    sealed = verify_sealed_exam(_SEALED)
    assert frozen["protocol"] == "p117-candidate-freeze-v1"
    assert frozen["candidate_identity_check"]["status"] == "passed"
    assert p117["candidate"]["frozen"] == frozen["adapter_tree_sha256"]
    assert p117["exam"]["seal_sha256"] == sealed["seal_sha256"]
    assert all(item["exam"]["dataset_sha256"] == sealed["dataset_sha256"] for item in (p117, p118, p119))
    assert all(row["adapter_applied"] is True for row in p117["adapter_rows"])
    labels = {case["case_id"]: case["correct"] for case in sealed["cases"]}
    assert labels == {row["case_id"]: row["reference"] for row in p117["adapter_rows"]}
    exam_margins = {case_id: data["margin"] for case_id, data in p118["margins"].items()}
    assert len(labels) == sealed["n"] == len(p117["adapter_rows"])
    assert labels.keys() == exam_margins.keys() and all(map(math.isfinite, exam_margins.values()))
    base_balanced = p117["base"]["balanced_accuracy"]
    gen_balanced = p117["adapter"]["balanced_accuracy"]

    splits, corpus_audits, pairwise = prepare_calibration_splits(_SEALED)
    verify_frozen_files(_MODEL, frozen["base_files_sha256"])
    verify_frozen_files(_ADAPTER, frozen["adapter_files_sha256"])
    revision = next((item.revision for item in ModelRegistry().list()
                     if "Qwen3-1.7B" in str(item.model_id)), None)
    assert revision == QWEN3_REVISION
    active_before = _digest(_ACTIVE)
    provider = LocalTransformersProvider(_MODEL, device="cpu", adapter_path=_ADAPTER)
    tokenizer, model = provider.load_required_adapter()
    assert not model.training and not any(param.requires_grad for param in model.parameters())

    results = []
    for seed, cases in splits.items():
        margins = [verdict_margin(
            model=model,
            tokenizer=tokenizer,
            prompt_text=p116_prompt(f"{case.expression} = {case.claimed_result}"),
        ).margin for case in cases]
        calibration_labels = [case.correct for case in cases]
        threshold = select_threshold(margins, calibration_labels)
        cal_balanced = balanced_accuracy_of(apply_threshold(margins, threshold), calibration_labels)
        predictions = apply_threshold([exam_margins[case_id] for case_id in labels], threshold)
        metrics = confusion(list(zip(labels.values(), predictions)))
        results.append({
            "seed": seed,
            "n": len(cases),
            "threshold": threshold,
            "calibration_balanced": round(cal_balanced, 4),
            "exam_balanced": metrics["balanced_accuracy"],
            "exam_accuracy": metrics["accuracy"],
            **{name: metrics[name] for name in ("tp", "fp", "tn", "fn")},
            "true_recall": metrics["correct_recall"],
            "false_recall": metrics["incorrect_recall"],
            "independence": corpus_audits[seed],
            "content_sha256": hashlib.sha256(
                "".join(sorted(case.content_hash for case in cases)).encode("ascii")
            ).hexdigest(),
        })

    assert _digest(_ACTIVE) == active_before, "adapter activation state changed during evaluation"
    assert {path.name: _digest(path) for path in paths} == inputs, "diagnostic inputs changed"
    verify_frozen_files(_ADAPTER, frozen["adapter_files_sha256"])
    verify_frozen_files(_MODEL, frozen["base_files_sha256"])

    report = {
        "protocol": PROTOCOL_VERSION,
        "note": "Four disjoint calibration splits, scored against saved P1.18 margins without new exam inference.",
        "seeds": list(SEEDS),
        "baseline": {
            "base_balanced": base_balanced,
            "generative_balanced": gen_balanced,
            "p119_threshold": p119["calibration_set"]["threshold"],
            "p119_exam_balanced": p119["calibrated_adapter"]["balanced_accuracy"],
        },
        "splits": results,
        "pairwise_overlap": pairwise,
        "threshold_summary": summarize_thresholds([row["threshold"] for row in results]),
        "stability": stability_verdict([row["exam_balanced"] for row in results], base_balanced, gen_balanced),
        "verification": {
            "base_revision": revision,
            "base_tree_sha256": frozen["base_tree_sha256"],
            "adapter_tree_sha256": frozen["adapter_tree_sha256"],
            "base_files_verified": True,
            "adapter_files_verified": True,
            "frozen_adapter_applied": True,
            "activation_unchanged": True,
            "active_adapter_present": active_before is not None,
            "exam_dataset_sha256": sealed["dataset_sha256"],
            "exam_seal_sha256": sealed["seal_sha256"],
            "input_files_sha256": inputs,
            "exam_inference_performed": False,
        },
        "learning_gain_verified": False,
        "adapter_activated": False,
        "training_performed": False,
    }
    if output := os.getenv("SYNAPSE_P120_EVIDENCE"):
        target = Path(output)
        pending = target.with_name(target.name + f".{os.getpid()}.tmp")
        pending.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pending.replace(target)
