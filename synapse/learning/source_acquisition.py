"""Safe acquisition of authoritative educational sources.

Only allow-listed HTTPS hosts are fetched. Content is treated as untrusted
data, never as instructions. Reference rights and training rights are recorded
separately; an official document is not automatically a training corpus.
"""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"
OFFICIAL_URL: str = "https://edsoo.ru/rabochie-programmy/"
FGOS_REESTR_URL: str = "https://fgosreestr.edsoo.ru/educational-programs"
ALLOWED_HOSTS: frozenset[str] = frozenset({"edsoo.ru", "fgosreestr.edsoo.ru"})
MAX_SOURCE_BYTES: int = 2_000_000
REQUEST_TIMEOUT_SECONDS: float = 20.0


class SourceAcquisitionError(ValueError):
    """Retrieval violated a safety or rights constraint."""


@dataclass(frozen=True)
class RetrievedSource:
    source_id: str
    url: str
    publisher: str
    title: str
    level: str
    subject: str
    retrieved_at: str
    http_status: int
    content_type: str
    content_hash: str
    content_bytes: int
    extraction_status: str
    legal_usage: dict[str, str]
    verification: dict[str, Any]
    curriculum_mapping: tuple[dict[str, Any], ...]
    local_path: str
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["curriculum_mapping"] = list(self.curriculum_mapping)
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def _validate_url(url: str) -> str:
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(url))
    except ValueError as exc:
        raise SourceAcquisitionError("invalid source URL") from exc
    if parts.scheme != "https" or not parts.hostname:
        raise SourceAcquisitionError("source must use HTTPS")
    if parts.username or parts.password:
        raise SourceAcquisitionError("credentials in source URL are forbidden")
    host = parts.hostname.casefold().removeprefix("www.")
    if host not in ALLOWED_HOSTS:
        raise SourceAcquisitionError(f"host is not allow-listed: {host}")
    return host


_TITLE_RE = re.compile(r"Федеральная рабочая программа[^\n]{0,160}")


def extract_curriculum(text: str, *, subject: str = "Математика") -> list[dict[str, Any]]:
    """Extract grounded titles from real page text; no invented requirements."""
    matches: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in _TITLE_RE.findall(text):
        title = " ".join(raw.split())
        if subject.casefold() not in title.casefold():
            continue
        key = title.casefold()
        if key in seen:
            continue
        seen.add(key)
        level = "basic"
        if "углубл" in key:
            level = "advanced"
        matches.append({
            "title": title,
            "subject": subject,
            "level": level,
            "citation": title[:160],
            "verified_in_source": True,
        })
    return matches


def fetch_official_source(
    *,
    workspace_root: str | Path,
    url: str = OFFICIAL_URL,
    subject: str = "Математика",
    source_id: str = "official-work-programs",
    fetcher: Any | None = None,
) -> RetrievedSource:
    """Fetch, hash, persist and ground an official source."""
    import httpx

    host = _validate_url(url)
    root = Path(workspace_root).expanduser().resolve()
    folder = root / ".synapse" / "learning" / "sources"
    folder.mkdir(parents=True, exist_ok=True)
    client = fetcher or httpx.Client(timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False)
    try:
        response = client.get(url, headers={"Accept": "text/html"})
    except Exception as exc:
        return RetrievedSource(
            source_id=source_id, url=url, publisher=host, title="", level="main",
            subject=subject, retrieved_at=datetime.now(UTC).isoformat(),
            http_status=0, content_type="", content_hash="", content_bytes=0,
            extraction_status="source_unavailable",
            legal_usage={"reading": "public_page", "retrieval": "allowed",
                         "reference": "allowed", "redistribution": "unverified",
                         "training": "unverified"},
            verification={"verified": False, "reason": f"{type(exc).__name__}: {exc}"[:300]},
            curriculum_mapping=(), local_path="",
        )
    if response.status_code != 200:
        return RetrievedSource(
            source_id=source_id, url=url, publisher=host, title="", level="main",
            subject=subject, retrieved_at=datetime.now(UTC).isoformat(),
            http_status=response.status_code,
            content_type=response.headers.get("content-type", ""),
            content_hash="", content_bytes=0, extraction_status="source_unavailable",
            legal_usage={"reading": "public_page", "retrieval": "allowed",
                         "reference": "allowed", "redistribution": "unverified",
                         "training": "unverified"},
            verification={"verified": False, "reason": f"HTTP {response.status_code}"},
            curriculum_mapping=(), local_path="",
        )
    content_type = response.headers.get("content-type", "").casefold()
    if "html" not in content_type and "text/plain" not in content_type:
        raise SourceAcquisitionError(f"unsupported content type: {content_type}")
    content = response.content
    if len(content) > MAX_SOURCE_BYTES:
        raise SourceAcquisitionError("source exceeds the size limit")
    text = content.decode(response.encoding or "utf-8", errors="replace")
    mapping = extract_curriculum(text, subject=subject)
    digest = hashlib.sha256(content).hexdigest()
    target = folder / f"{source_id}-{digest[:12]}.html"
    target.write_bytes(content)
    return RetrievedSource(
        source_id=source_id, url=url, publisher=host,
        title="Рабочие программы – Единое содержание общего образования",
        level="main", subject=subject,
        retrieved_at=datetime.now(UTC).isoformat(), http_status=200,
        content_type=response.headers.get("content-type", ""),
        content_hash=digest, content_bytes=len(content),
        extraction_status="extracted" if mapping else "no_matching_titles",
        legal_usage={
            "reading": "public_page", "retrieval": "allowed", "reference": "allowed",
            "redistribution": "unverified", "training": "unverified",
        },
        verification={
            "verified": bool(mapping),
            "method": "official_host_and_title_extraction",
            "note": "Only official program requirements are used; full text is not training data.",
        },
        curriculum_mapping=tuple(mapping), local_path=str(target),
    )


__all__ = [
    "ALLOWED_HOSTS", "FGOS_REESTR_URL", "MAX_SOURCE_BYTES", "OFFICIAL_URL",
    "PROTOCOL_VERSION", "RetrievedSource", "SourceAcquisitionError",
    "extract_curriculum", "fetch_official_source",
]
