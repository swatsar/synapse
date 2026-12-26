"""The Actions coverage summary must validate every matrix result independently."""

import json

import pytest

from scripts.ci_coverage import coverage_summary

pytestmark = pytest.mark.unit


def _report(root, version, covered):
    folder = root / f"coverage-{version}"
    folder.mkdir()
    totals = {"num_statements": 100, "covered_lines": covered, "percent_covered": covered}
    (folder / "coverage.json").write_text(json.dumps({"totals": totals}), encoding="utf-8")


def test_summary_checks_each_python_version(tmp_path):
    _report(tmp_path, "3.11", 80)
    _report(tmp_path, "3.12", 95)
    summary = coverage_summary(tmp_path, ("3.11", "3.12"), 80)
    assert "| 3.11 | 80 | 100 | 80.00% |" in summary
    assert "| 3.12 | 95 | 100 | 95.00% |" in summary


@pytest.mark.parametrize("covered", [79, 101, -1])
def test_invalid_or_below_threshold_report_fails(tmp_path, covered):
    _report(tmp_path, "3.11", 100)
    _report(tmp_path, "3.12", covered)
    with pytest.raises(ValueError, match="3.12"):
        coverage_summary(tmp_path, ("3.11", "3.12"), 80)


def test_inconsistent_rate_fails(tmp_path):
    _report(tmp_path, "3.11", 90)
    report = tmp_path / "coverage-3.11" / "coverage.json"
    data = json.loads(report.read_text(encoding="utf-8"))
    data["totals"]["percent_covered"] = 10
    report.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="Inconsistent"):
        coverage_summary(tmp_path, ("3.11",), 80)


def test_missing_report_fails(tmp_path):
    _report(tmp_path, "3.12", 100)
    with pytest.raises(FileNotFoundError):
        coverage_summary(tmp_path, ("3.11", "3.12"), 80)
