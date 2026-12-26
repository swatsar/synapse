"""Generate read-only Markdown model/dataset cards from recorded evidence.

Inputs are the existing registry.json, lineage.json and dataset-snapshot JSON
files. Output is written only to ``--out-dir``. The script never downloads,
evaluates, trains, activates or promotes anything, and it never modifies its
inputs.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

from synapse.models.cards import (
    build_dataset_card,
    build_model_card,
    render_dataset_card,
    render_model_card,
)


def _load(path: Path) -> Any:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload


def _slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-")
    return slug or "card"


def _model_records(registry_path: Path | None, lineage_path: Path | None) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if registry_path is not None and registry_path.is_file():
        payload = _load(registry_path)
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            raise ValueError(f"{registry_path}: expected an object with a 'models' list")
        for item in models:
            if not isinstance(item, dict):
                raise ValueError(f"{registry_path}: every model entry must be an object")
            records.append(item)
    if lineage_path is not None and lineage_path.is_file():
        payload = _load(lineage_path)
        entries = payload.get("records") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            raise ValueError(f"{lineage_path}: expected an object with a 'records' list")
        for item in entries:
            if not isinstance(item, dict):
                raise ValueError(f"{lineage_path}: every lineage entry must be an object")
            records.append(item)
    return records


def _dataset_records(paths: list[Path]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(path)
        payload = _load(path)
        if not isinstance(payload, dict) or not payload.get("snapshot_id"):
            raise ValueError(f"{path}: expected a dataset snapshot object with 'snapshot_id'")
        records.append(payload)
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", default="", help="path to .synapse/models/registry.json")
    parser.add_argument("--lineage", default="", help="path to .synapse/models/lineage.json")
    parser.add_argument(
        "--dataset", action="append", default=[], help="dataset snapshot JSON (repeatable)"
    )
    parser.add_argument("--out-dir", required=True, help="directory for generated Markdown cards")
    args = parser.parse_args(argv)

    try:
        registry_path = Path(args.registry) if args.registry else None
        lineage_path = Path(args.lineage) if args.lineage else None
        models = _model_records(registry_path, lineage_path)
        datasets = _dataset_records([Path(item) for item in args.dataset])
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    used: set[str] = set()

    for record in models:
        model_id = str(record.get("model_id") or "model")
        version = str(record.get("version") or record.get("revision") or "unversioned")
        name = f"model-{_slug(model_id)}-{_slug(version)}.md"
        candidate = name
        suffix = 2
        while candidate in used:
            candidate = f"{name[:-3]}-{suffix}.md"
            suffix += 1
        used.add(candidate)
        path = out_dir / candidate
        path.write_text(render_model_card(build_model_card(record)), encoding="utf-8")
        written.append(path)

    for record in datasets:
        path = out_dir / f"dataset-{_slug(str(record['snapshot_id']))}.md"
        path.write_text(render_dataset_card(build_dataset_card(record)), encoding="utf-8")
        written.append(path)

    for path in written:
        print(path)
    if not written:
        print("no cards generated: no registry, lineage or dataset inputs were provided")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
