"""Shared validation helpers for the cognition store and HTTP adapters."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any, Iterable, Mapping

from synapse.cognition.models import (
    CognitionValidationError,
    PROTOCOL_VERSION,
)

_MAX_TAGS = 32
_MAX_TAG_CHARS = 64
_SECRET_KEY_PARTS = (
    "secret",
    "token",
    "password",
    "passwd",
    "credential",
    "api_key",
    "apikey",
    "authorization",
    "private_key",
)
_SECRET_TEXT_PATTERNS = (
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret|password|passwd|pwd|access[_-]?token|"
        r"refresh[_-]?token|auth[_-]?token|client[_-]?secret|private[_-]?key|"
        r"authorization)\b\s*(?:[:=]|is)\s*[\"']?[A-Za-z0-9_\-./+=]{6,}"
    ),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[A-Z0-9]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\."),
)


def clean_text(
    value: Any,
    field: str,
    max_len: int,
    *,
    required: bool = False,
) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise CognitionValidationError(f"{field} must be a string")
    text = value.strip()
    if required and not text:
        raise CognitionValidationError(f"{field} is required")
    if len(text) > max_len:
        raise CognitionValidationError(f"{field} exceeds {max_len} characters")
    if "\x00" in text:
        raise CognitionValidationError(f"{field} contains a null byte")
    return text


def normalize_ws(value: str) -> str:
    return " ".join(str(value or "").split())


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def contains_secret_text(value: str) -> bool:
    return any(pattern.search(value) for pattern in _SECRET_TEXT_PATTERNS)


def reject_secret_keys(value: Any, path: str = "metadata") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise CognitionValidationError(f"{path} keys must be strings")
            lowered = key.lower()
            if any(part in lowered for part in _SECRET_KEY_PARTS):
                raise CognitionValidationError(
                    f"{path} field {key!r} looks like a secret-bearing key"
                )
            reject_secret_keys(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            reject_secret_keys(item, f"{path}[{index}]")


def validate_json_mapping(value: Any, *, field: str, max_bytes: int) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise CognitionValidationError(f"{field} must be a JSON object")
    reject_secret_keys(value, field)
    try:
        encoded = canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise CognitionValidationError(f"{field} must be JSON-serializable") from exc
    if len(encoded.encode("utf-8")) > max_bytes:
        raise CognitionValidationError(f"{field} exceeds {max_bytes} bytes")
    if contains_secret_text(encoded):
        raise CognitionValidationError(f"{field} appears to contain a secret value")
    return json.loads(encoded)


def normalize_tags(tags: Iterable[str] | None) -> tuple[str, ...]:
    if tags is None:
        return ()
    if isinstance(tags, (str, bytes)) or not isinstance(tags, Iterable):
        raise CognitionValidationError("tags must be a list of strings")
    cleaned: list[str] = []
    for tag in tags:
        if not isinstance(tag, str):
            raise CognitionValidationError("tags must be strings")
        text = tag.strip().lower()
        if not text:
            continue
        if len(text) > _MAX_TAG_CHARS:
            raise CognitionValidationError(f"tag exceeds {_MAX_TAG_CHARS} characters")
        if "\x00" in text:
            raise CognitionValidationError("tag contains a null byte")
        if text not in cleaned:
            cleaned.append(text)
    if len(cleaned) > _MAX_TAGS:
        raise CognitionValidationError(f"at most {_MAX_TAGS} tags are allowed")
    return tuple(cleaned)


def parse_iso(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CognitionValidationError(f"{field} must be an ISO timestamp")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise CognitionValidationError(f"{field} must be an ISO timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def utc_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


__all__ = [
    "PROTOCOL_VERSION",
    "canonical_json",
    "clean_text",
    "contains_secret_text",
    "normalize_tags",
    "normalize_ws",
    "parse_iso",
    "reject_secret_keys",
    "sha256_text",
    "utc_datetime",
    "validate_json_mapping",
]
