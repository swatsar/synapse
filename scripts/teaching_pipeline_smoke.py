"""Synthetic integration smoke of the gated teaching-to-LoRA pipeline.

This script is NOT a scientific demonstration of capability acquisition. The
teaching material and examiner verdict are explicit fixtures. It proves only
that the audited gates can drive a real LoRA parameter update into an isolated
candidate adapter without touching the active model.

Resource plan: one local model load, one optimizer step, one GPU, one adapter
directory. Do not run concurrently with other GPU training jobs.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from synapse.development import (
    DevelopmentVectorStore,
    TeachingTrainingPipeline,
    UserDevelopmentVector,
    workspace_id_for,
)
from synapse.development.examination import ExaminationResult
from synapse.learning import TeachingSession

EXPLANATIONS = (
    "To add two fractions, rewrite both with a common denominator, then add the numerators and simplify.",
    "For a/b + c/d, a common denominator is b*d, giving (a*d + b*c)/(b*d).",
    "Always reduce the final fraction by dividing numerator and denominator by their greatest common divisor.",
    "When denominators already match, keep the denominator and add only the numerators.",
    "For subtraction, use the same common-denominator rule and subtract the second numerator.",
    "A negative sign applies to the whole numerator; keep the denominator positive.",
    "Check the result by converting both operands and the answer to decimals.",
    "If the numerator is zero, the simplified fraction is zero regardless of the denominator.",
)


def run(workspace: Path, base_model: Path, steps: int, require_gpu: bool) -> dict:
    workspace.mkdir(parents=True, exist_ok=True)
    vector = UserDevelopmentVector(
        owner_id="smoke",
        workspace_id=workspace_id_for(workspace),
        domains=["research"],
        learning_priorities=["fraction arithmetic"],
    )
    vector.training_permissions = {"allow_training": True, "require_explicit_consent": True}
    store = DevelopmentVectorStore(workspace / ".synapse" / "development.sqlite3")
    try:
        store.save(vector)
    finally:
        store.close()

    session = TeachingSession(
        session_id="ts_smoke_pipeline",
        student_model="Qwen3-1.7B",
        teacher_id="synthetic-fixture",
        target_capability="fraction arithmetic",
        learning_objective="SYNTHETIC PIPELINE SMOKE - not a competence claim",
        privacy_status="restricted",
        training_usage_rights="synthetic_training_data",
    )
    for text in EXPLANATIONS:
        session.add_explanation(text)
    session.add_independent_evidence("synthetic fixture gate", source="pipeline-smoke", passed=True)

    examination = ExaminationResult(
        examination_id="exam_smoke_pipeline",
        session_id=session.session_id,
        capability=session.target_capability,
        passed=True,
        model_only_score=1.0,
        assisted_score=1.0,
        teacher_dependency=0.0,
        baseline=None,
        holdout_count=3,
        independent_evidence_count=1,
        reasons=("SYNTHETIC FIXTURE - pipeline smoke only",),
    )
    result = TeachingTrainingPipeline(workspace).run(
        session,
        examination=examination,
        base_model=base_model,
        steps=steps,
        require_gpu=require_gpu,
        owner_approved=True,
        owner_id="smoke",
    )
    payload = result.to_dict()
    payload["notice"] = "SYNTHETIC FIXTURE: real parameter update, no competence claim"
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workspace",
        default=os.getenv(
            "SYNAPSE_SMOKE_WORKSPACE",
            str(Path(os.getenv("TEMP", ".")) / "synapse-pipeline-smoke"),
        ),
    )
    parser.add_argument(
        "--base-model",
        default=str(Path(__file__).resolve().parent.parent / ".synapse" / "models" / "Qwen--Qwen3-1.7B"),
    )
    parser.add_argument("--steps", type=int, default=1)
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument("--output", default="")
    args = parser.parse_args()
    payload = run(Path(args.workspace).expanduser(), Path(args.base_model).expanduser(), args.steps, not args.cpu)
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    print(text)
    return 0 if payload["status"] in {"completed", "skipped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
