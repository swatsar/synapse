"""Generate a read-only CycloneDX JSON SBOM from installed Python metadata.

No install, no download, no dependency resolution: the inventory is exactly
what ``importlib.metadata`` reports for the current environment. A missing
license is recorded as missing, not guessed.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from synapse.audit.sbom import DEFAULT_PROJECT_NAME, build_sbom, sbom_summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="path for the generated SBOM JSON")
    parser.add_argument("--project-name", default=DEFAULT_PROJECT_NAME)
    parser.add_argument("--project-version", default="")
    parser.add_argument("--pretty", action="store_true", help="indent the JSON output")
    args = parser.parse_args(argv)

    sbom = build_sbom(
        project_name=args.project_name,
        project_version=args.project_version or None,
    )
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        sbom,
        indent=2 if args.pretty else None,
        ensure_ascii=False,
        separators=None if args.pretty else (",", ":"),
    )
    output.write_text(payload + "\n", encoding="utf-8")

    summary = sbom_summary(sbom)
    print(
        f"wrote {output}: {summary['components']} components, "
        f"{summary['unknown_license']} without a recorded license"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
