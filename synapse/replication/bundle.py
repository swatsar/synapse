"""Portable, hash-verified agent state bundles.

A bundle is a filesystem artifact, not a network replication protocol. It is
safe to export/import locally and can later be transported through a governed
peer channel. Secrets and raw provider credentials are deliberately excluded.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "1.0"
MAX_BUNDLE_ENTRIES = 10_000
MAX_BUNDLE_MEMBER_BYTES = 2 * 1024 * 1024 * 1024
MAX_BUNDLE_TOTAL_BYTES = 4 * 1024 * 1024 * 1024


class ReplicaBundleError(RuntimeError):
    """Raised when a bundle is malformed, unsafe, or fails integrity checks."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _workspace_root() -> Path:
    return Path(os.getenv("SYNAPSE_WORKSPACE_ROOT", os.getcwd())).expanduser().resolve()


def _relative_safe(path: Path, root: Path) -> str:
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ReplicaBundleError(f"path escapes workspace: {path}")
    return str(resolved.relative_to(root)).replace("\\", "/")


def _safe_member_path(raw: Any) -> str:
    """Validate a POSIX-style archive member path on every host OS."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ReplicaBundleError("unsafe or empty bundle path")
    if raw.startswith("/") or "\\" in raw or ":" in raw:
        raise ReplicaBundleError(f"unsafe or absolute bundle path: {raw}")
    parts = raw.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ReplicaBundleError(f"unsafe or non-canonical bundle path: {raw}")
    return raw


def _collect_files(root: Path) -> list[tuple[Path, str]]:
    """Collect portable state while excluding caches, secrets, and runtime locks."""
    candidates = [
        root / ".synapse" / "memory.sqlite3",
        root / ".synapse" / "workspace.sqlite3",
        root / ".synapse" / "work.sqlite3",
        root / ".synapse" / "experience.sqlite3",
        root / ".synapse" / "config.sqlite3",
        root / ".synapse" / "memory_vault.json",
        root / ".synapse" / "trajectories",
        root / ".synapse" / "datasets",
        root / ".synapse" / "models",
        root / ".synapse" / "adapters",
        root / "synapse" / "skills",
        root / "synapse" / "plugins",
    ]
    found: list[tuple[Path, str]] = []
    for candidate in candidates:
        if candidate.is_file():
            # Candidate files are an explicit allow-list of portable state.
            found.append((candidate, _relative_safe(candidate, root)))
        elif candidate.is_dir():
            for item in candidate.rglob("*"):
                if not item.is_file() or any(
                    part in {"__pycache__", ".git"} for part in item.parts
                ):
                    continue
                rel = _relative_safe(item, root)
                if any(token in item.name.lower() for token in ("secret", "credential", ".env")):
                    continue
                found.append((item, rel))
    return sorted(found, key=lambda item: item[1])


def export_bundle(destination: str | Path, *, root: str | Path | None = None) -> dict[str, Any]:
    workspace = Path(root or _workspace_root()).expanduser().resolve()
    destination = Path(destination).expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    files = _collect_files(workspace)
    if len(files) > MAX_BUNDLE_ENTRIES:
        raise ReplicaBundleError("too many files for a replica bundle")
    entries = []
    total_size = 0
    for path, rel in files:
        size = path.stat().st_size
        total_size += size
        if size > MAX_BUNDLE_MEMBER_BYTES or total_size > MAX_BUNDLE_TOTAL_BYTES:
            raise ReplicaBundleError("replica bundle exceeds size limit")
        entries.append({"path": rel, "sha256": _sha256(path), "size": size})
    manifest = {
        "schema_version": "1.0",
        "protocol_version": PROTOCOL_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "source_workspace": str(workspace),
        "files": entries,
        "secrets_excluded": True,
    }
    with tempfile.TemporaryDirectory(prefix="synapse_replica_") as staging:
        staging_path = Path(staging)
        for path, rel in files:
            target = staging_path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        (staging_path / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        temporary_destination = destination.with_suffix(destination.suffix + ".tmp")
        with zipfile.ZipFile(
            temporary_destination, "w", compression=zipfile.ZIP_DEFLATED
        ) as archive:
            for path in sorted(staging_path.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(staging_path).as_posix())
        os.replace(temporary_destination, destination)
    manifest["bundle_sha256"] = _sha256(destination)
    return manifest


def verify_bundle(bundle: str | Path) -> dict[str, Any]:
    bundle = Path(bundle).expanduser().resolve()
    if not bundle.is_file():
        raise ReplicaBundleError("bundle not found")
    try:
        with zipfile.ZipFile(bundle) as archive:
            names = set(archive.namelist())
            if "manifest.json" not in names:
                raise ReplicaBundleError("manifest.json is missing")
            try:
                manifest = json.loads(archive.read("manifest.json"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise ReplicaBundleError("manifest.json is invalid") from exc
            if not isinstance(manifest, dict) or not isinstance(manifest.get("files", []), list):
                raise ReplicaBundleError("manifest.json has invalid structure")
            files = manifest.get("files", [])
            if len(files) > MAX_BUNDLE_ENTRIES:
                raise ReplicaBundleError("too many entries in replica bundle")
            seen: set[str] = set()
            total_size = 0
            for entry in files:
                if not isinstance(entry, dict):
                    raise ReplicaBundleError("invalid manifest entry")
                rel = _safe_member_path(entry.get("path"))
                if rel == "manifest.json" or rel in seen:
                    raise ReplicaBundleError(f"duplicate or reserved bundle path: {rel}")
                seen.add(rel)
                if rel not in names:
                    raise ReplicaBundleError(f"unsafe or missing bundle path: {rel}")
                info = archive.getinfo(rel)
                if info.is_dir() or info.file_size > MAX_BUNDLE_MEMBER_BYTES:
                    raise ReplicaBundleError(f"unsafe bundle entry: {rel}")
                total_size += info.file_size
                if total_size > MAX_BUNDLE_TOTAL_BYTES:
                    raise ReplicaBundleError("uncompressed bundle exceeds size limit")
                if "size" in entry:
                    try:
                        declared = int(entry["size"])
                    except (TypeError, ValueError) as exc:
                        raise ReplicaBundleError(f"invalid size for bundle path: {rel}") from exc
                    if declared != info.file_size:
                        raise ReplicaBundleError(f"size mismatch: {rel}")
                expected = entry.get("sha256")
                if not isinstance(expected, str) or len(expected) != 64:
                    raise ReplicaBundleError(f"missing sha256 for bundle path: {rel}")
                digest = hashlib.sha256()
                with archive.open(rel) as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
                if digest.hexdigest() != expected:
                    raise ReplicaBundleError(f"hash mismatch: {rel}")
    except zipfile.BadZipFile as exc:
        raise ReplicaBundleError("bundle is not a valid zip archive") from exc
    return {
        "valid": True,
        "bundle": str(bundle),
        "manifest": manifest,
        "bundle_sha256": _sha256(bundle),
    }


def import_bundle(
    bundle: str | Path, *, root: str | Path | None = None, overwrite: bool = False
) -> dict[str, Any]:
    verification = verify_bundle(bundle)
    workspace = Path(root or _workspace_root()).expanduser().resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    entries = verification["manifest"].get("files", [])
    imported: list[str] = []
    skipped_existing = 0
    with zipfile.ZipFile(Path(bundle).expanduser().resolve()) as archive:
        for entry in entries:
            rel = _safe_member_path(entry["path"])
            target = (workspace / rel).resolve()
            if not target.is_relative_to(workspace):
                raise ReplicaBundleError(f"path escapes workspace: {rel}")
            if target.exists() and not overwrite:
                skipped_existing += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            handle_fd, temp_name = tempfile.mkstemp(prefix=".synapse-import-", dir=target.parent)
            try:
                with os.fdopen(handle_fd, "wb") as destination, archive.open(rel) as source:
                    shutil.copyfileobj(source, destination, length=1024 * 1024)
                    destination.flush()
                    os.fsync(destination.fileno())
                os.replace(temp_name, target)
            except Exception:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
                raise
            imported.append(rel)
    return {
        "valid": True,
        "imported": imported,
        "skipped_existing": skipped_existing,
        "manifest": verification["manifest"],
    }


__all__ = ["ReplicaBundleError", "export_bundle", "verify_bundle", "import_bundle"]
