"""Policy checks and verification for model artifacts.

This module never imports or executes artifact code. It validates sources,
resolves paths inside the model root, rejects symlink escapes and computes a
deterministic SHA-256 over the artifact files.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROTOCOL_VERSION = "1.0"
_REPO_ID = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_DEFAULT_HOSTS = {"huggingface.co", "hf.co"}


def validate_source(source: str) -> str | None:
    value = (source or "").strip()
    if not value or ".." in value or "\x00" in value:
        return "invalid model source"
    if _REPO_ID.match(value):
        return None  # canonical hub repo id
    try:
        parts = urlsplit(value)
    except ValueError:
        return "invalid model source URL"
    if parts.scheme not in {"https", "http"} or not parts.hostname:
        return "model source must be an http(s) URL or a repo id"
    if parts.username or parts.password:
        return "credentials in model source URL are not allowed"
    allowed = {
        item.strip().lower()
        for item in os.getenv(
            "SYNAPSE_MODEL_ALLOWED_HOSTS", ",".join(sorted(_DEFAULT_HOSTS))
        ).split(",")
        if item.strip()
    }
    if parts.hostname.lower() not in allowed:
        return "model source host is not on the allow-list"
    return None


def resolve_inside(root: Path, candidate: Path) -> Path | None:
    """Resolve a path and reject traversal and symlink escapes."""
    resolved_root = Path(root).expanduser().resolve()
    try:
        resolved = Path(candidate).expanduser().resolve()
        resolved.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    # Reject symlinks anywhere between the filesystem root and the artifact.
    current = resolved
    while current != current.parent:
        if current.is_symlink():
            return None
        if current == resolved_root:
            break
        current = current.parent
    return resolved


def artifact_digest(path: Path, *, max_bytes: int) -> tuple[str, int] | None:
    """SHA-256 over sorted relative file paths and contents, with a size cap."""
    digest = hashlib.sha256()
    total = 0
    try:
        files = sorted(
            item for item in path.rglob("*") if item.is_file() and not item.is_symlink()
        )
    except OSError:
        return None
    for item in files:
        try:
            relative = item.relative_to(path).as_posix().encode("utf-8")
            data = item.read_bytes()
        except OSError:
            return None
        total += len(relative) + len(data)
        if total > max_bytes:
            return None
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest(), total
