"""Unit tests for the read-only stdlib SBOM generator (section 64)."""

from __future__ import annotations

import json

import pytest

from scripts.generate_sbom import main
from synapse.audit.sbom import SBOM_FORMAT, SBOM_SPEC_VERSION, build_sbom, sbom_summary

pytestmark = pytest.mark.unit


class _Dist:
    """Minimal importlib.metadata-like distribution for deterministic tests."""

    def __init__(
        self,
        name: str,
        version: str,
        license: str | None = None,
        license_expression: str | None = None,
    ):
        self.name = name
        self.version = version
        metadata = {"Name": name, "Version": version}
        if license is not None:
            metadata["License"] = license
        if license_expression is not None:
            metadata["License-Expression"] = license_expression
        self.metadata = metadata


def test_sbom_is_sorted_deduped_and_does_not_invent_licenses():
    sbom = build_sbom(
        [
            _Dist("Zeta", "1.0"),
            _Dist("alpha_pkg", "2.0", license="MIT"),
            _Dist("alpha-pkg", "2.0"),
            _Dist("broken", ""),
        ],
        project_version="3.4.1",
        timestamp="2026-12-02T00:00:00+00:00",
    )
    names = [component["name"] for component in sbom["components"]]
    assert names == ["alpha_pkg", "Zeta"]  # PEP 503 dedupe + case-insensitive sort
    assert sbom["bomFormat"] == SBOM_FORMAT
    assert sbom["specVersion"] == SBOM_SPEC_VERSION
    assert sbom["metadata"]["timestamp"] == "2026-12-02T00:00:00+00:00"
    assert sbom["metadata"]["component"]["name"] == "synapse-agent"
    assert sbom["metadata"]["component"]["version"] == "3.4.1"

    by_name = {component["name"]: component for component in sbom["components"]}
    assert by_name["alpha_pkg"]["licenses"] == [{"license": {"name": "MIT"}}]
    assert by_name["alpha_pkg"]["purl"] == "pkg:pypi/alpha-pkg@2.0"
    assert by_name["Zeta"]["licenses"] == []
    assert by_name["Zeta"]["properties"] == [{"name": "synapse:license_recorded", "value": "false"}]


def test_license_expression_wins_and_purl_normalizes():
    sbom = build_sbom(
        [_Dist("PyYAML", "6.0.1", license="legacy", license_expression="Apache-2.0")],
        project_version=None,
        timestamp="2026-12-02T00:00:00+00:00",
    )
    component = sbom["components"][0]
    assert component["purl"] == "pkg:pypi/pyyaml@6.0.1"
    assert component["licenses"] == [{"license": {"name": "Apache-2.0"}}]
    assert component["properties"] == [{"name": "synapse:license_recorded", "value": "true"}]


def test_serial_number_is_deterministic_and_order_independent():
    first = [
        _Dist("b-pkg", "1.0", license="MIT"),
        _Dist("a-pkg", "1.0"),
    ]
    one = build_sbom(first, project_version="3.4.1", timestamp="2026-12-02T00:00:00+00:00")
    two = build_sbom(
        list(reversed(first)), project_version="3.4.1", timestamp="2026-12-02T00:00:00+00:00"
    )
    assert one["serialNumber"] == two["serialNumber"]
    assert one["serialNumber"].startswith("urn:uuid:")


def test_summary_is_inventory_not_a_safety_verdict():
    sbom = build_sbom(
        [_Dist("a", "1.0"), _Dist("b", "2.0", license="MIT")],
        project_version="3.4.1",
        timestamp="2026-12-02T00:00:00+00:00",
    )
    summary = sbom_summary(sbom)
    assert summary["components"] == 2
    assert summary["unknown_license"] == 1
    assert summary["read_only"] is True
    assert "not a vulnerability or licence-compliance verdict" in summary["note"]


def test_cli_writes_valid_sbom_from_current_environment(tmp_path):
    output = tmp_path / "sbom.json"
    code = main(
        [
            "--output",
            str(output),
            "--project-version",
            "3.4.1",
            "--pretty",
        ]
    )
    assert code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["bomFormat"] == SBOM_FORMAT
    assert payload["specVersion"] == SBOM_SPEC_VERSION
    assert payload["metadata"]["component"]["name"] == "synapse-agent"
    assert payload["metadata"]["component"]["version"] == "3.4.1"
    assert len(payload["components"]) > 0
    assert any(item["name"].lower() == "pydantic" for item in payload["components"])
    for component in payload["components"]:
        assert component["purl"].startswith("pkg:pypi/")
        assert component["version"]
        assert isinstance(component["licenses"], list)
