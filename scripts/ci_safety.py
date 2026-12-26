"""Fail CI if Safety omits a direct dependency or ignores any entry."""

import json
import re
import sys
from pathlib import Path


def manifest(text: str) -> dict[str, str]:
    """The application manifest contains one exact release per package."""
    result = {}
    for raw in text.splitlines():
        line = raw.partition("#")[0].strip()
        if not line:
            continue
        match = re.fullmatch(r"([a-zA-Z0-9][a-zA-Z0-9_.-]*)==([0-9]+(?:\.[0-9]+)*)", line)
        if not match:
            raise ValueError("Expected an exact version on every dependency")
        name = re.sub(r"[-_.]+", "-", match[1]).lower()
        if name in result:
            raise ValueError(f"Duplicate dependency {name}")
        result[name] = match[2]
    if not result:
        raise ValueError("No packages to check")
    return result


def validate(report: dict, expected: dict[str, str]) -> None:
    meta = report["report_meta"]
    packages = report["scanned_packages"]
    if not expected or meta["packages_found"] != len(expected) or set(packages) != set(expected):
        raise ValueError("Safety package set does not match the application manifest")
    for name, version in expected.items():
        package = packages[name]
        specs = [item["specifier"] for item in package["requirements"]]
        if package["version"] != version or specs != [f"=={version}"]:
            raise ValueError(f"Safety did not check the pinned version of {name}")
    if meta["vulnerabilities_ignored"] != 0 or report["ignored_vulnerabilities"] != []:
        raise ValueError("Safety ignored entries")
    if meta["vulnerabilities_found"] != 0 or report["vulnerabilities"] != []:
        raise ValueError("Safety reported unresolved entries")


if __name__ == "__main__":
    requirements, result = map(Path, sys.argv[1:])
    expected = manifest(requirements.read_text(encoding="utf-8"))
    validate(json.loads(result.read_bytes()), expected)
    print(f"Safety verified {len(expected)} exact direct dependencies, 0 found, 0 ignored")
