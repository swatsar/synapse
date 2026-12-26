"""Check every Cobertura report and publish a GitHub Actions job summary."""

import argparse
import math
import os
import tomllib
from pathlib import Path
from xml.etree import ElementTree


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
        report = directory / f"coverage-{version}" / "coverage.xml"
        root = ElementTree.parse(report).getroot()
        total = int(root.attrib["lines-valid"])
        covered = int(root.attrib["lines-covered"])
        if root.tag != "coverage" or not 0 <= covered <= total or total == 0:
            raise ValueError(f"Invalid coverage counts for Python {version}")
        rate = covered / total
        # coverage.py rounds the XML rate to four significant digits.
        if not math.isclose(rate, float(root.attrib["line-rate"]), abs_tol=0.0001):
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
