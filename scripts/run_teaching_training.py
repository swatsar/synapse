"""Run one owner-approved, evidence-gated candidate training from a session.

This script never promotes an adapter by itself. It writes a candidate into
`.synapse/adapters/` and prints the machine-checkable evidence so an operator
can review the promotion gate.

Example:
    python scripts/run_teaching_training.py --session-id ts_... \
        --base-model .synapse/models/Qwen--Qwen3-1.7B --owner-approved --steps 1
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from synapse.development import TeachingTrainingPipeline
from synapse.development.examination import ExaminationResult
from synapse.learning.sessions import TeachingSessionStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--base-model", default=os.getenv("SYNAPSE_AUTONOMY_TRAIN_MODEL", ""))
    parser.add_argument("--owner-id", default="")
    parser.add_argument("--steps", type=int, default=1)
    parser.add_argument("--cpu", action="store_true", help="allow training without CUDA")
    parser.add_argument("--owner-approved", action="store_true", help="explicit owner consent")
    args = parser.parse_args(argv)

    workspace = Path(os.getenv("SYNAPSE_WORKSPACE_ROOT", os.getcwd())).expanduser()
    sessions = TeachingSessionStore(workspace / ".synapse" / "teaching.sqlite3")
    try:
        session = sessions.get(args.session_id)
    finally:
        sessions.close()
    if session is None:
        parser.error(f"teaching session not found: {args.session_id}")
    if not session.independent_examination:
        parser.error("session has no independent examination; run /teaching/sessions/{id}/examine first")
    examination = ExaminationResult.from_dict(session.independent_examination)

    result = TeachingTrainingPipeline(workspace).run(
        session,
        examination=examination,
        base_model=args.base_model,
        steps=args.steps,
        require_gpu=not args.cpu,
        owner_approved=args.owner_approved,
        owner_id=args.owner_id,
    )
    print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
    return 0 if result.status in {"completed", "skipped"} else 1


if __name__ == "__main__":
    sys.exit(main())
