"""Guard the application manifest and the two required Safety checks."""

import copy
import tomllib
from pathlib import Path

import pytest

from scripts.ci_safety import manifest, validate

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]


def test_all_application_dependencies_are_checked():
    expected = manifest((ROOT / "requirements.txt").read_text(encoding="utf8"))
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf8"))["project"]
    assert expected == manifest("\n".join(project["dependencies"]))
    assert "chromadb" not in expected
    assert len(expected) >= 17


@pytest.mark.parametrize("spec", ["demo>=1.0", "demo==1.*", "demo", "demo==1\ndemo==2", ""])
def test_fail_closed_on_unpinned_or_ambiguous_manifest(spec):
    with pytest.raises(ValueError):
        manifest(spec)


def test_report_cannot_drop_ignore_or_substitute_packages():
    report = {
        "report_meta": {
            "packages_found": 1,
            "vulnerabilities_found": 0,
            "vulnerabilities_ignored": 0,
        },
        "scanned_packages": {"demo": {"version": "1.2", "requirements": [{"specifier": "==1.2"}]}},
        "vulnerabilities": [],
        "ignored_vulnerabilities": [],
    }
    validate(report, {"demo": "1.2"})
    for key in ("vulnerabilities", "ignored_vulnerabilities"):
        broken = copy.deepcopy(report)
        broken[key].append({"ignored": True})
        with pytest.raises(ValueError):
            validate(broken, {"demo": "1.2"})
    for expected in ({"demo": "1.1"}, {"other": "1.2"}, {"demo": "1.2", "other": "1"}):
        with pytest.raises(ValueError):
            validate(report, expected)
    report["report_meta"]["vulnerabilities_ignored"] = 93
    with pytest.raises(ValueError):
        validate(report, {"demo": "1.2"})
