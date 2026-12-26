"""Read-only dependency and licence inventory report (tasks.md section 64).

Joins a generated SBOM with the declarations in ``pyproject.toml``. It reports
gaps only: declared-but-not-installed dependencies, installed components without
a recorded licence, and recorded licence counts. It performs no compatibility
analysis and gives no legal or compliance verdict.
"""

from __future__ import annotations

import re
import tomllib
from collections import Counter
from pathlib import Path
from typing import Any, Mapping

from synapse.audit.sbom import normalize_name

STATUS: str = "EXPERIMENTAL"
UNKNOWN_LICENSE: str = "not recorded"
PROTOCOL_VERSION: str = "1.0"

_DEP_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def dependency_name(requirement: str) -> str | None:
    """Extract and normalise the distribution name from a PEP 508 requirement."""
    match = _DEP_NAME.match(str(requirement or ""))
    if match is None:
        return None
    return normalize_name(match.group(1))


def load_pyproject(path: str | Path) -> dict[str, Any]:
    """Read project declarations with stdlib ``tomllib`` (no install, no network)."""
    with Path(path).open("rb") as handle:
        payload = tomllib.load(handle)
    project = payload.get("project") or {}
    license_value = project.get("license")
    if isinstance(license_value, Mapping):
        license_value = license_value.get("text") or license_value.get("file")

    def names(items: Any) -> list[str]:
        result: list[str] = []
        for item in items or []:
            name = dependency_name(str(item))
            if name is not None:
                result.append(name)
        return result

    optional: dict[str, list[str]] = {}
    for extra, items in (project.get("optional-dependencies") or {}).items():
        optional[str(extra)] = names(items)

    return {
        "name": str(project.get("name") or ""),
        "version": str(project.get("version") or ""),
        "requires_python": project.get("requires-python"),
        "declared_license": license_value,
        "dependencies": names(project.get("dependencies")),
        "optional_dependencies": optional,
    }


def _license_text(component: Mapping[str, Any] | None) -> str:
    if component is None:
        return UNKNOWN_LICENSE
    names: list[str] = []
    for entry in component.get("licenses") or []:
        if not isinstance(entry, Mapping):
            continue
        license_block = entry.get("license")
        if isinstance(license_block, Mapping):
            name = license_block.get("name")
            if name:
                names.append(str(name))
    return "; ".join(names) if names else UNKNOWN_LICENSE


def _rows(names: list[str], components: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in names:
        component = components.get(name)
        rows.append(
            {
                "dependency": name,
                "installed": component is not None,
                "version": component.get("version") if component is not None else None,
                "license": _license_text(component) if component is not None else None,
            }
        )
    return rows


def build_license_report(sbom: Mapping[str, Any], project: Mapping[str, Any]) -> dict[str, Any]:
    """Build a gap report from an SBOM and pyproject declarations (no I/O)."""
    components = list(sbom.get("components") or [])
    by_name: dict[str, Mapping[str, Any]] = {}
    for component in components:
        name = str(component.get("name") or "")
        if name:
            by_name[normalize_name(name)] = component

    declared_rows = _rows(
        [
            name
            for name in (dependency_name(str(dep)) for dep in project.get("dependencies") or [])
            if name
        ],
        by_name,
    )
    missing = [row["dependency"] for row in declared_rows if not row["installed"]]
    unknown_license = [
        {"name": component.get("name"), "version": component.get("version")}
        for component in components
        if not (component.get("licenses") or [])
    ]
    counts = Counter(_license_text(component) for component in components)
    license_counts = dict(sorted(counts.items(), key=lambda item: (-item[1], item[0].lower())))

    optional_rows: dict[str, list[dict[str, Any]]] = {}
    for extra, names in (project.get("optional_dependencies") or {}).items():
        normalized = [name for name in (dependency_name(str(dep)) for dep in names or []) if name]
        optional_rows[str(extra)] = _rows(normalized, by_name)

    return {
        "protocol_version": PROTOCOL_VERSION,
        "status": STATUS,
        "project": dict(project),
        "component_count": len(components),
        "declared": declared_rows,
        "declared_not_installed": missing,
        "optional": optional_rows,
        "unknown_license": unknown_license,
        "license_counts": license_counts,
        "read_only": True,
        "notes": [
            "Inventory only: no legal compatibility analysis and no compliance verdict.",
            "`not recorded` means package metadata did not provide a licence; it is not reclassified.",
            "Transitive dependencies appear in counts but are not treated as direct declarations.",
            "A missing or unknown licence is a gap to review, not proof of non-compliance.",
        ],
    }


def _cell(value: Any) -> str:
    if value is None or value == "":
        return UNKNOWN_LICENSE
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_license_report(report: Mapping[str, Any]) -> str:
    """Render the gap report as Markdown (no I/O, no new claims)."""
    project = report.get("project") or {}
    name = project.get("name") or "unknown project"
    version = project.get("version") or ""
    lines: list[str] = []
    lines.append(f"# Dependency licence inventory: {name} {version}".rstrip())
    lines.append("")
    lines.append(
        f"**Status: {STATUS}.** Generated by joining `pyproject.toml` declarations with "
        "the installed-environment SBOM."
    )
    lines.append("")
    lines.append(
        "> This is an inventory and gap report. It is not a legal compatibility "
        "analysis, not a compliance verdict, and not a vulnerability scan."
    )
    lines.append("")
    lines.append("## Project")
    lines.append("")
    lines.append("| field | value |")
    lines.append("|---|---|")
    lines.append(f"| Name | {_cell(name)} |")
    lines.append(f"| Version | {_cell(version)} |")
    lines.append(f"| Requires Python | {_cell(project.get('requires_python'))} |")
    lines.append(f"| Declared project licence | {_cell(project.get('declared_license'))} |")
    lines.append(f"| Installed components inventoried | {report.get('component_count')} |")
    lines.append("")

    lines.append("## Declared dependencies")
    lines.append("")
    lines.append("| dependency | installed | version | recorded licence |")
    lines.append("|---|---|---|---|")
    for row in report.get("declared") or []:
        lines.append(
            f"| {_cell(row.get('dependency'))} | "
            f"{'yes' if row.get('installed') else 'no'} | "
            f"{_cell(row.get('version'))} | {_cell(row.get('license'))} |"
        )
    lines.append("")

    lines.append("## Optional dependency groups")
    lines.append("")
    optional = report.get("optional") or {}
    if optional:
        for extra, rows in optional.items():
            lines.append(f"### `{extra}`")
            lines.append("")
            lines.append("| dependency | installed | version | recorded licence |")
            lines.append("|---|---|---|---|")
            for row in rows:
                lines.append(
                    f"| {_cell(row.get('dependency'))} | "
                    f"{'yes' if row.get('installed') else 'no'} | "
                    f"{_cell(row.get('version'))} | {_cell(row.get('license'))} |"
                )
            lines.append("")
    else:
        lines.append("No optional dependency groups were declared.")
        lines.append("")

    lines.append("## Declared but not installed")
    lines.append("")
    missing = list(report.get("declared_not_installed") or [])
    if missing:
        for item in missing:
            lines.append(f"- `{item}`")
    else:
        lines.append("None: every declared dependency name is present in the SBOM.")
    lines.append("")

    lines.append("## Installed components without a recorded licence")
    lines.append("")
    unknown = list(report.get("unknown_license") or [])
    if unknown:
        lines.append("| component | version |")
        lines.append("|---|---|")
        for item in unknown:
            lines.append(f"| {_cell(item.get('name'))} | {_cell(item.get('version'))} |")
    else:
        lines.append("None: every inventoried component recorded a licence.")
    lines.append("")

    lines.append("## Recorded licence counts")
    lines.append("")
    lines.append("| licence | components |")
    lines.append("|---|---:|")
    for license_name, count in (report.get("license_counts") or {}).items():
        lines.append(f"| {_cell(license_name)} | {count} |")
    lines.append("")

    lines.append("## Method and limits")
    lines.append("")
    for note in report.get("notes") or []:
        lines.append(f"- {note}")
    lines.append("")
    return "\n".join(lines)


def report_summary(report: Mapping[str, Any]) -> dict[str, Any]:
    """Return a compact summary for CLI output and reports."""
    return {
        "status": report.get("status"),
        "component_count": report.get("component_count"),
        "declared": len(report.get("declared") or []),
        "declared_not_installed": len(report.get("declared_not_installed") or []),
        "unknown_license": len(report.get("unknown_license") or []),
        "read_only": True,
    }


__all__ = [
    "PROTOCOL_VERSION",
    "STATUS",
    "UNKNOWN_LICENSE",
    "build_license_report",
    "dependency_name",
    "load_pyproject",
    "render_license_report",
    "report_summary",
]
