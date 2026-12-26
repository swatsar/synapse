"""Read-only CycloneDX-style SBOM generation from installed Python metadata.

Uses only the standard library (``importlib.metadata``). It does not install,
resolve, download or modify dependencies. Names, versions and licenses are
copied from what the environment records; a missing license is emitted as an
empty ``licenses`` list plus an explicit property, never guessed.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

import json
import platform
import re
import uuid
from datetime import UTC, datetime
from typing import Any, Iterable

SBOM_FORMAT: str = "CycloneDX"
SBOM_SPEC_VERSION: str = "1.5"
TOOL_NAME: str = "synapse-sbom"
TOOL_VERSION: str = "1.0"
DEFAULT_PROJECT_NAME: str = "synapse-agent"
SERIAL_NAMESPACE = uuid.UUID("6f9619ff-8b86-d011-b42d-00c04fc964ff")


def _metadata_get(metadata: Any, key: str) -> str | None:
    if metadata is None:
        return None
    getter = getattr(metadata, "get", None)
    if callable(getter):
        value = getter(key)
    else:
        value = None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize_name(name: str) -> str:
    """PEP 503 normalisation, used for deterministic purls and dedup."""
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _license_entries(license_value: str | None) -> list[dict[str, Any]]:
    if not license_value:
        return []
    return [{"license": {"name": license_value}}]


def _component(distribution: Any) -> dict[str, Any] | None:
    metadata = getattr(distribution, "metadata", None)
    try:
        name = str(getattr(distribution, "name", "") or "").strip()
    except Exception:
        name = ""
    try:
        version = str(getattr(distribution, "version", "") or "").strip()
    except Exception:
        version = ""
    if not name:
        name = _metadata_get(metadata, "Name") or ""
    if not version:
        version = _metadata_get(metadata, "Version") or ""
    if not name or not version:
        return None

    normalized = normalize_name(name)
    purl = f"pkg:pypi/{normalized}@{version}"
    license_value = _metadata_get(metadata, "License-Expression") or _metadata_get(
        metadata, "License"
    )
    return {
        "type": "library",
        "bom-ref": purl,
        "name": name,
        "version": version,
        "purl": purl,
        "licenses": _license_entries(license_value),
        "properties": [
            {"name": "synapse:license_recorded", "value": "true" if license_value else "false"},
        ],
    }


def build_sbom(
    distributions: Iterable[Any] | None = None,
    *,
    project_name: str = DEFAULT_PROJECT_NAME,
    project_version: str | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build a CycloneDX 1.5 JSON-compatible SBOM (no I/O, no network)."""
    if distributions is None:
        import importlib.metadata as metadata_module

        distributions = metadata_module.distributions()

    components: dict[tuple[str, str], dict[str, Any]] = {}
    for distribution in distributions:
        component = _component(distribution)
        if component is None:
            continue
        key = (normalize_name(str(component["name"])), str(component["version"]))
        components.setdefault(key, component)

    ordered = sorted(components.values(), key=lambda item: (item["name"].lower(), item["version"]))
    unknown_license = sum(1 for item in ordered if not item["licenses"])
    serial_seed = json.dumps(
        {
            "project": project_name,
            "version": project_version,
            "components": [(item["purl"], bool(item["licenses"])) for item in ordered],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    serial = uuid.uuid5(SERIAL_NAMESPACE, serial_seed)

    project_component: dict[str, Any] = {
        "type": "application",
        "bom-ref": f"pkg:pypi/{normalize_name(project_name)}"
        + (f"@{project_version}" if project_version else ""),
        "name": project_name,
    }
    if project_version:
        project_component["version"] = project_version

    return {
        "bomFormat": SBOM_FORMAT,
        "specVersion": SBOM_SPEC_VERSION,
        "serialNumber": f"urn:uuid:{serial}",
        "version": 1,
        "metadata": {
            "timestamp": timestamp or datetime.now(UTC).isoformat(),
            "tools": {
                "components": [{"type": "application", "name": TOOL_NAME, "version": TOOL_VERSION}]
            },
            "component": project_component,
            "properties": [
                {"name": "synapse:python_version", "value": platform.python_version()},
                {"name": "synapse:platform", "value": platform.platform()},
                {"name": "synapse:component_count", "value": str(len(ordered))},
                {"name": "synapse:unknown_license_count", "value": str(unknown_license)},
                {"name": "synapse:read_only", "value": "true"},
            ],
        },
        "components": ordered,
    }


def sbom_summary(sbom: dict[str, Any]) -> dict[str, Any]:
    """Return a small honest summary; never claims a dependency is safe."""
    components = list(sbom.get("components") or [])
    unknown = sum(1 for item in components if not item.get("licenses"))
    return {
        "bomFormat": sbom.get("bomFormat"),
        "specVersion": sbom.get("specVersion"),
        "components": len(components),
        "unknown_license": unknown,
        "read_only": True,
        "note": "SBOM is an inventory, not a vulnerability or licence-compliance verdict",
    }


__all__ = [
    "DEFAULT_PROJECT_NAME",
    "SBOM_FORMAT",
    "SBOM_SPEC_VERSION",
    "TOOL_NAME",
    "TOOL_VERSION",
    "build_sbom",
    "normalize_name",
    "sbom_summary",
]
