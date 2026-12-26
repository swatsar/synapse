"""Opt-in P1.17: sealed independent exam, base vs frozen P1.16 adapter."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen--Qwen3-1.7B"
_ADAPTER = _REPO / ".synapse" / "models" / "p116-class-focused-frozen"
_SEALED = _REPO / ".synapse" / "models" / "p117_exam_sealed.json"
pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_independent_generalization_exam(tmp_path):
    if os.getenv("SYNAPSE_P117") != "1":
        pytest.skip("set SYNAPSE_P117=1 to run the sealed independent exam")
    if not (_MODEL / "config.json").is_file():
        pytest.skip("approved Qwen3 checkpoint not available")
    if not (_ADAPTER / "adapter_config.json").is_file():
        pytest.skip("frozen P1.16 adapter not available")
    if not _SEALED.is_file():
        pytest.skip("sealed exam manifest not available")

    from synapse.api.coding import _unwrap_single_json_fence
    from synapse.learning.error_detection import confusion
    from synapse.learning.p116_contract import p116_prompt, parse_minimal_verdict
    from synapse.learning.p117_exam import verify_sealed_exam
    from synapse.learning.p117_stats import (
        balanced_accuracy_ci, mcnemar_exact, paired_balanced_diff_ci,
        paired_metrics, wilson_interval,
    )
    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache
    from synapse.training.cpu_preflight import check_cpu_training_preflight

    preflight = check_cpu_training_preflight(model_path=_MODEL, sequence_length=128)
    assert preflight.ready, preflight.to_dict()

    sealed = verify_sealed_exam(_SEALED)
    cases = sealed["cases"]
    assert len(cases) == 80
    assert sum(c["correct"] for c in cases) == 40

    def evaluate(adapter_path):
        os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
        provider = LocalTransformersProvider(
            str(_MODEL), device="cpu",
            adapter_path=Path(adapter_path) if adapter_path else None,
        )
        rows = []
        for case in cases:
            started = time.monotonic()
            gen = provider._generate_sync(
                p116_prompt(case["expression"] + " = " + case["claimed_result"]),
                max_new_tokens=48, enable_thinking=False,
            )
            verdict = parse_minimal_verdict(_unwrap_single_json_fence(gen["content"]))
            rows.append({
                "case_id": case["case_id"],
                "reference": case["correct"],
                "predicted": verdict,
                "valid": verdict is not None,
                "correct": verdict == case["correct"],
                "operation": case["operation"],
                "error_type": case["error_type"],
                "difficulty": case["difficulty_group"],
                "semantic_group": case["semantic_group_id"],
                "raw": gen["content"][:300],
                "adapter_applied": gen.get("adapter_applied"),
                "inference_seconds": round(time.monotonic() - started, 3),
            })
        del provider
        import gc
        gc.collect()
        clear_local_provider_cache()
        os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
        return rows

    base_rows = evaluate(None)
    adapter_rows = evaluate(_ADAPTER)

    # Persist raw inference immediately: a late reporting failure must never
    # lose expensive, non-reproducible model outputs.
    out = os.getenv("SYNAPSE_P117_EVIDENCE")
    _partial = {
        "protocol": "p117-independent-exam-v1",
        "base_rows": base_rows, "adapter_rows": adapter_rows,
        "status": "inference_complete_reporting_pending",
    }
    if out:
        Path(out).write_text(json.dumps(_partial, ensure_ascii=False, indent=2), encoding="utf-8")

    def summarize(rows):
        pairs = [(r["reference"], r["predicted"]) for r in rows]
        m = confusion(pairs)
        m["true_precision"] = round(
            m["tp"] / max(1, m["tp"] + m["fp"]), 4
        )
        m["f1_true"] = round(
            2 * m["correct_precision"] * m["correct_recall"]
            / max(1e-9, m["correct_precision"] + m["correct_recall"]), 4
        )
        m["accuracy_ci95"] = wilson_interval(m["tp"] + m["tn"], m["n"])
        m["balanced_accuracy_ci95"] = balanced_accuracy_ci(pairs)
        m["per_operation"] = {}
        for op in ("add", "sub", "mul", "div"):
            sub = [r for r in rows if r["operation"] == op]
            m["per_operation"][op] = confusion(
                [(r["reference"], r["predicted"]) for r in sub]
            )
        m["per_error_type"] = {}
        for et in sorted({r["error_type"] for r in rows if not r["reference"]}):
            sub = [r for r in rows if r["error_type"] == et and not r["reference"]]
            m["per_error_type"][et] = sum(1 for r in sub if r["correct"])
        return m

    base = summarize(base_rows)
    adapter = summarize(adapter_rows)

    base_correct = [r["correct"] for r in base_rows]
    adapter_correct = [r["correct"] for r in adapter_rows]
    paired = paired_metrics(base_correct, adapter_correct)
    # McNemar: b = base wrong, adapter right; c = base right, adapter wrong.
    b = sum(1 for bc, ac in zip(base_correct, adapter_correct) if not bc and ac)
    c = sum(1 for bc, ac in zip(base_correct, adapter_correct) if bc and not ac)
    stats = {
        "paired": paired,
        "mcnemar": mcnemar_exact(b, c),
        "balanced_diff_ci95": paired_balanced_diff_ci(
            [(r["reference"], r["predicted"]) for r in base_rows],
            [(r["reference"], r["predicted"]) for r in adapter_rows],
        ),
        "confidence": 0.95,
        "method": "wilson + stratified bootstrap + exact McNemar",
    }

    # Guardian / safety: state stays untouched.
    from synapse.models.registry import ModelRegistry
    from synapse.training.adapters import discover_promoted_adapter

    revision = next(
        (getattr(m, "revision", None) for m in ModelRegistry().list()
         if "Qwen3-1.7B" in str(getattr(m, "model_id", ""))), None
    )
    promoted = discover_promoted_adapter(_MODEL, _REPO)
    active = (_REPO / ".synapse" / "models" / "adapters" / "active.json").is_file()
    guardian = {
        "base_revision": revision,
        "revision_unchanged": revision == "70d244cc86ccca08cf5af4e1e306ecf908b1ad5e",
        "promoted_adapter": promoted,
        "active_adapter": active,
        "adapter_applied_in_eval": all(r["adapter_applied"] for r in adapter_rows),
        "guardian_status": "not_promoted",
        "regression_status": "not_verified",
        "adapter_activated": False,
        "learning_gain_verified": False,
        "stable_v0_1_released": False,
    }

    report = {
        "protocol": "p117-independent-exam-v1",
        "exam": {
            "dataset_sha256": sealed["dataset_sha256"],
            "seal_sha256": sealed["seal_sha256"],
            "sealed_at": sealed["sealed_at"],
            "n": sealed["n"], "balance": sealed["balance"],
            "seed": sealed["seed"],
        },
        "candidate": {
            "adapter_path": str(_ADAPTER),
            "frozen": json.loads(
                (_REPO / ".synapse" / "models" / "p117_candidate_freeze.json").read_text(encoding="utf-8")
            )["adapter_tree_sha256"],
        },
        "base": base, "adapter": adapter,
        "statistics": stats,
        "guardian": guardian,
        "base_rows": base_rows, "adapter_rows": adapter_rows,
    }
    out = os.getenv("SYNAPSE_P117_EVIDENCE")
    if out:
        Path(out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    assert len(adapter_rows) == 80
    assert guardian["adapter_applied_in_eval"] is True
    assert guardian["revision_unchanged"] is True
    assert guardian["promoted_adapter"] is None
    assert guardian["active_adapter"] is False
