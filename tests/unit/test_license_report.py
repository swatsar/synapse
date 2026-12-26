"""Unit tests for the read-only dependency/licence gap report (section 64)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.generate_license_report import main
from synapse.audit.licenses import (
    STATUS,
    UNKNOWN_LICENSE,
    build_license_report,
    dependency_name,
    load_pyproject,
    render_license_report,
    report_summary,
)
from synapse.audit.sbom import build_sbom

pytestmark = pytest.mark.unit

TIMESTAMP = "2026-12-02T00:00:00+00:00"


class _Dist:
    def __init__(self, name: str, version: str, license: str | None = None):
        self.name = name
        self.version = version
        self.metadata = {"Name": name, "Version": version}
        if license is not None:
            self.metadata["License"] = license


def _sbom():
    return build_sbom(
        [_Dist("alpha", "2.0", "MIT"), _Dist("beta", "1.0")],
        project_version="3.4.1",
        timestamp=TIMESTAMP,
    )


def test_dependency_name_handles_extras_markers_and_case():
    assert dependency_name("PyYAML[extra]>=6.0; python_version>'3.10'") == "pyyaml"
    assert dependency_name("synapse-agent[gui,dev]") == "synapse-agent"
    assert dependency_name("") is None


def test_load_pyproject_real_declarations():
    project = load_pyproject(Path(__file__).resolve().parents[2] / "pyproject.toml")
    assert project["name"] == "synapse-agent"
    assert project["version"] == "3.4.1"
    assert project["declared_license"] == "MIT"
    assert "pydantic" in project["dependencies"]
    assert "dev" in project["optional_dependencies"]


def test_report_finds_gaps_and_unknown_licenses():
    project = {
        "name": "example",
        "version": "1.0",
        "requires_python": ">=3.11",
        "declared_license": "MIT",
        "dependencies": ["alpha>=2", "missing>=1"],
        "optional_dependencies": {"dev": ["beta"]},
    }
    report = build_license_report(_sbom(), project)

    assert report["status"] == STATUS
    assert report["component_count"] == 2
    assert [row["dependency"] for row in report["declared"]] == ["alpha", "missing"]
    assert report["declared"][0]["installed"] is True
    assert report["declared"][0]["license"] == "MIT"
    assert report["declared"][1]["installed"] is False
    assert report["declared_not_installed"] == ["missing"]
    assert report["unknown_license"] == [{"name": "beta", "version": "1.0"}]
    assert report["license_counts"][UNKNOWN_LICENSE] == 1
    assert report["license_counts"]["MIT"] == 1
    assert report["optional"]["dev"][0]["installed"] is True
    assert report["read_only"] is True

    text = render_license_report(report)
    assert STATUS in text
    assert "not a legal compatibility analysis" in text
    assert "not a compliance verdict" in text
    assert "compliant" not in text.lower()

    summary = report_summary(report)
    assert summary["component_count"] == 2
    assert summary["declared_not_installed"] == 1
    assert summary["unknown_license"] == 1


def test_cli_end_to_end_and_inputs_are_read_only(tmp_path):
    sbom_path = tmp_path / "sbom.json"
    sbom_path.write_text(json.dumps(_sbom()), encoding="utf-8")
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "\n".join(
            [
                "[project]",
                'name = "example"',
                'version = "1.0"',
                'license = "MIT"',
                'requires-python = ">=3.11"',
                'dependencies = ["alpha>=1", "missing>=1"]',
            ]
        ),
        encoding="utf-8",
    )
    before = {p.name: p.read_bytes() for p in (sbom_path, pyproject)}
    output = tmp_path / "report.md"

    code = main(
        [
            "--sbom",
            str(sbom_path),
            "--pyproject",
            str(pyproject),
            "--output",
            str(output),
        ]
    )

    assert code == 0
    text = output.read_text(encoding="utf-8")
    assert "# Dependency licence inventory: example 1.0" in text
    assert "| alpha | yes | 2.0 | MIT |" in text
    assert "| missing | no |" in text
    assert "| beta | 1.0 |" in text
    assert before == {p.name: p.read_bytes() for p in (sbom_path, pyproject)}


def test_cli_rejects_invalid_sbom(tmp_path):
    sbom_path = tmp_path / "sbom.json"
    sbom_path.write_text("[]", encoding="utf-8")
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "x"\nversion = "1"\n', encoding="utf-8")
    code = main(
        [
            "--sbom",
            str(sbom_path),
            "--pyproject",
            str(pyproject),
            "--output",
            str(tmp_path / "report.md"),
        ]
    )
    assert code == 2
