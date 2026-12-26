"""Run the reproducible trajectory-A demonstration (narrow formal task).

The teaching material comes from a deterministic exact-Fraction teacher, the
exam is the sealed P1.17 holdout, and no external model is consulted. This
measures one hypothesis (H3) on one task class; it is not a general
intelligence claim.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from synapse.development import (
    DemonstrationConfig,
    DevelopmentVectorStore,
    UserDevelopmentVector,
    run_trajectory_a,
    workspace_id_for,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", default=os.getenv("SYNAPSE_WORKSPACE_ROOT", "."))
    parser.add_argument(
        "--base-model",
        default=str(Path(__file__).resolve().parent.parent / ".synapse" / "models" / "Qwen--Qwen3-1.7B"),
    )
    parser.add_argument("--owner-id", default="demo")
    parser.add_argument("--n-train", type=int, default=8)
    parser.add_argument("--n-exam", type=int, default=20)
    parser.add_argument("--steps", type=int, default=2)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--output", default="")
    parser.add_argument(
        "--owner-approved",
        action="store_true",
        help="explicitly permit one isolated candidate training run",
    )
    args = parser.parse_args()

    workspace = Path(args.workspace).expanduser()
    if args.owner_approved:
        vector = UserDevelopmentVector(
            owner_id=args.owner_id,
            workspace_id=workspace_id_for(workspace),
            domains=["research"],
            learning_priorities=["verify fraction arithmetic claims"],
        )
        vector.training_permissions = {"allow_training": True, "require_explicit_consent": True}
        store = DevelopmentVectorStore(workspace / ".synapse" / "development.sqlite3")
        try:
            store.save(vector)
        finally:
            store.close()
    else:
        parser.error("trajectory A requires --owner-approved for the candidate training")

    from synapse.development.demonstration import default_evaluator

    config = DemonstrationConfig(
        n_train=args.n_train,
        n_exam=args.n_exam,
        steps=args.steps,
        trainer_kwargs={
            "chat_template": True,
            "p116_class_focused": True,
            "p116_alpha": 0.8,
            "micro_batch_size": 2,
            "gradient_accumulation_steps": 2,
        },
    )
    result = run_trajectory_a(
        workspace,
        args.base_model,
        config=config,
        evaluator=lambda cases, *, base_model, adapter_path: default_evaluator(
            cases, base_model=base_model, adapter_path=adapter_path, device=args.device
        ),
        owner_id=args.owner_id,
    )
    text = json.dumps(result.to_dict(), indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    print(text)
    return 0 if result.training.get("status") == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
