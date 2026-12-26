"""Check every coverage.py JSON report and publish a GitHub Actions job summary."""

import argparse
import json
import math
import os
import tomllib
from pathlib import Path


def coverage_summary(directory: Path, versions: tuple[str, ...], threshold: float) -> str:
    rows = [
        "## Test coverage",
        "",
        f"Required line coverage per Python version is {threshold:g}%.",
        "",
        "| Python | Covered lines | Total lines | Coverage |",
        "| --- | ---: | ---: | ---: |",
    ]
    for version in versions:
        report = directory / f"coverage-{version}" / "coverage.json"
        totals = json.loads(report.read_text(encoding="utf-8"))["totals"]
        total = totals["num_statements"]
        covered = totals["covered_lines"]
        if (
            type(total) is not int
            or type(covered) is not int
            or not 0 <= covered <= total
            or not total
        ):
            raise ValueError(f"Invalid coverage counts for Python {version}")
        rate = covered / total
        percentage = totals.get("percent_statements_covered", totals["percent_covered"])
        if not math.isclose(100 * rate, percentage, abs_tol=0.0001):
            raise ValueError(f"Inconsistent coverage rate for Python {version}")
        if 100 * covered < threshold * total:
            raise ValueError(f"Python {version} coverage {rate:.2%} is below {threshold:g}%")
        rows.append(f"| {version} | {covered} | {total} | {rate:.2%} |")
    return "\n".join(rows) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("versions", nargs="+")
    args = parser.parse_args()
    with Path("pyproject.toml").open("rb") as config:
        threshold = tomllib.load(config)["tool"]["coverage"]["report"]["fail_under"]
    summary = coverage_summary(args.directory, tuple(args.versions), threshold)
    print(summary, end="")
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as stream:
            stream.write(summary)


if __name__ == "__main__":
    main()
