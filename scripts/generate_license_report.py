"""Generate a read-only dependency/licence gap report from an SBOM + pyproject.

Reads the SBOM produced by ``scripts/generate_sbom.py`` and the project
declarations in ``pyproject.toml``, then writes Markdown to ``--output``. It
performs no install, no network request, no compatibility analysis and no
compliance verdict.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from synapse.audit.licenses import (
    build_license_report,
    load_pyproject,
    render_license_report,
    report_summary,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sbom", required=True, help="path to the generated SBOM JSON")
    parser.add_argument("--pyproject", default="pyproject.toml", help="path to pyproject.toml")
    parser.add_argument("--output", required=True, help="path for the generated Markdown report")
    args = parser.parse_args(argv)

    try:
        sbom = json.loads(Path(args.sbom).read_text(encoding="utf-8"))
        if not isinstance(sbom, dict):
            raise ValueError("SBOM JSON must be an object")
        project = load_pyproject(args.pyproject)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    report = build_license_report(sbom, project)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_license_report(report), encoding="utf-8")

    summary = report_summary(report)
    print(
        f"wrote {output}: {summary['component_count']} components, "
        f"{summary['declared_not_installed']} declared-but-missing, "
        f"{summary['unknown_license']} without a recorded licence"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
