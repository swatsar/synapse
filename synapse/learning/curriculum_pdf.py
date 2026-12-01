"""Fetch and parse the official federal mathematics curriculum PDF.

Uses the existing host allow-list and safe retrieval contract. PDF text is
untrusted data. Competencies are grounded in exact page numbers and snippets;
nothing is invented when extraction is incomplete.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.learning.source_acquisition import (
    ALLOWED_HOSTS, MAX_SOURCE_BYTES, SourceAcquisitionError, _validate_url,
)

PROTOCOL_VERSION: str = "1.0"
OFFICIAL_PDF_URL: str = (
    "https://edsoo.ru/wp-content/uploads/2025/07/"
    "2025_ooo_frp_matematika-5-9_baza.pdf"
)
EXTRACTION_VERSION: str = "pypdf-v1"
GRADE_5_PAGES: tuple[int, ...] = (14, 15, 16, 17)

COMPETENCY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("fraction_concept", "Представление о дроби как способе записи части величины"),
    ("proper_improper", "Правильные и неправильные дроби"),
    ("basic_property", "Основное свойство дроби"),
    ("simplification", "Сокращение дробей"),
    ("comparison", "Сравнение дробей"),
    ("addition_subtraction", "Сложение и вычитание дробей"),
    ("word_problems", "Решение основных задач на дроби"),
    ("verification", "Проверка результата арифметического"),
)


@dataclass(frozen=True)
class CurriculumCompetency:
    competency_id: str
    title: str
    page: int
    snippet: str
    source_id: str
    verified_in_pdf: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CurriculumDocument:
    source_id: str
    url: str
    publisher: str
    program: str
    grade_range: str
    level: str
    edition: str
    retrieved_at: str
    http_status: int
    pdf_hash: str
    pdf_bytes: int
    extraction_version: str
    page_count: int
    extraction_status: str
    rights: dict[str, str]
    competencies: tuple[CurriculumCompetency, ...]
    local_path: str
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["competencies"] = [item.to_dict() for item in self.competencies]
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def fetch_curriculum_pdf(
    *, workspace_root: str | Path,
    url: str = OFFICIAL_PDF_URL,
    source_id: str = "frp-math-5-9-2025",
    fetcher: Any | None = None,
) -> CurriculumDocument:
    import httpx

    _validate_url(url)
    root = Path(workspace_root).expanduser().resolve()
    folder = root / ".synapse" / "learning" / "sources"
    folder.mkdir(parents=True, exist_ok=True)
    client = fetcher or httpx.Client(timeout=60, follow_redirects=False)
    try:
        response = client.get(url, headers={"Accept": "application/pdf"})
    except Exception as exc:
        return _unavailable(url, source_id, f"{type(exc).__name__}: {exc}"[:300])
    if response.status_code != 200:
        return _unavailable(url, source_id, f"HTTP {response.status_code}")
    if "pdf" not in response.headers.get("content-type", "").casefold():
        raise SourceAcquisitionError("source is not a PDF document")
    payload = response.content
    if len(payload) > MAX_SOURCE_BYTES * 4:
        raise SourceAcquisitionError("curriculum PDF exceeds the size limit")
    digest = hashlib.sha256(payload).hexdigest()
    path = folder / f"{source_id}-{digest[:12]}.pdf"
    path.write_bytes(payload)
    return extract_curriculum_pdf(
        pdf_path=path, url=url, source_id=source_id,
        retrieved_at=datetime.now(UTC).isoformat(), http_status=200,
    )


def _unavailable(url: str, source_id: str, reason: str) -> CurriculumDocument:
    return CurriculumDocument(
        source_id=source_id, url=url, publisher="", program="", grade_range="",
        level="", edition="", retrieved_at=datetime.now(UTC).isoformat(),
        http_status=0, pdf_hash="", pdf_bytes=0,
        extraction_version=EXTRACTION_VERSION, page_count=0,
        extraction_status="source_unavailable",
        rights={"reading": "public", "retrieval": "allowed",
                "reference": "allowed", "training": "unverified"},
        competencies=(), local_path="",
    )


def extract_curriculum_pdf(
    *, pdf_path: str | Path, url: str, source_id: str,
    retrieved_at: str, http_status: int,
) -> CurriculumDocument:
    """Parse the real PDF and ground each competency in an exact page."""
    from pypdf import PdfReader

    path = Path(pdf_path).expanduser().resolve()
    reader = PdfReader(str(path))
    pages = reader.pages
    competencies: list[CurriculumCompetency] = []
    inspected: list[int] = []
    for number in GRADE_5_PAGES:
        if number > len(pages):
            continue
        inspected.append(number)
        text = pages[number - 1].extract_text() or ""
        for competency_id, needle in COMPETENCY_PATTERNS:
            index = text.find(needle)
            if index < 0:
                continue
            snippet = " ".join(text[max(0, index - 80):index + len(needle) + 160].split())
            competencies.append(CurriculumCompetency(
                competency_id=competency_id, title=needle, page=number,
                snippet=snippet[:400], source_id=source_id, verified_in_pdf=True,
            ))
    cover = (pages[0].extract_text() or "") if pages else ""
    status = (
        "extracted" if competencies
        else "incomplete_extraction" if inspected
        else "source_unavailable"
    )
    return CurriculumDocument(
        source_id=source_id, url=url, publisher="edsoo.ru",
        program="Федеральная рабочая программа основного общего образования «Математика»",
        grade_range="5–9", level="базовый", edition="2025",
        retrieved_at=retrieved_at, http_status=http_status,
        pdf_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
        pdf_bytes=path.stat().st_size,
        extraction_version=EXTRACTION_VERSION, page_count=len(pages),
        extraction_status=status,
        rights={
            "reading": "public", "retrieval": "allowed",
            "reference": "allowed", "redistribution": "unverified",
            "training": "unverified",
        },
        competencies=tuple(competencies), local_path=str(path),
    )


__all__ = [
    "COMPETENCY_PATTERNS", "EXTRACTION_VERSION", "GRADE_5_PAGES",
    "OFFICIAL_PDF_URL", "PROTOCOL_VERSION", "CurriculumCompetency",
    "CurriculumDocument", "extract_curriculum_pdf", "fetch_curriculum_pdf",
]
