"""Validate the powered retention-factorial plan; never runs a GPU job.

Examples:
    python scripts/validate_powered_experiment.py
    python scripts/validate_powered_experiment.py --stage stage1 --format markdown
    python scripts/validate_powered_experiment.py --plan plan.json --output report.json

Exit codes: 0 = ready, 2 = blocked, 1 = invalid input.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from pydantic import ValidationError

from synapse.development.powered_experiment import (
    dumps_plan_payload,
    load_plan,
    plan_payload,
    render_preflight_markdown,
    stage1_plan,
    target_plan,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", help="JSON plan; otherwise the built-in target/stage1 plan")
    parser.add_argument(
        "--stage",
        choices=("target", "stage1"),
        default="target",
        help="built-in plan to validate when --plan is omitted",
    )
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--output", default="")
    args = parser.parse_args(argv)

    try:
        plan = (
            load_plan(args.plan)
            if args.plan
            else (stage1_plan() if args.stage == "stage1" else target_plan())
        )
    except (OSError, ValueError, ValidationError) as exc:
        print(json.dumps({"status": "invalid_plan", "error": str(exc)}, ensure_ascii=False))
        return 1

    payload = plan_payload(plan)
    if args.format == "markdown":
        text = render_preflight_markdown(plan, payload["preflight"])
    else:
        text = dumps_plan_payload(plan)

    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
        print(
            f"wrote {args.output}: {payload['preflight']['status']}, "
            f"blockers={len(payload['preflight']['blockers'])}"
        )
    else:
        print(text)

    return 0 if payload["preflight"]["status"] == "ready" else 2


if __name__ == "__main__":
    raise SystemExit(main())
