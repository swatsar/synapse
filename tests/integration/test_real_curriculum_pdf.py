"""Opt-in real official curriculum PDF extraction with page citations."""
from __future__ import annotations

import os

import pytest

from synapse.learning.curriculum_pdf import (
    OFFICIAL_PDF_URL, fetch_curriculum_pdf,
)

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_real_pdf_curriculum_extraction(tmp_path):
    if os.getenv("SYNAPSE_REAL_PDF") != "1":
        pytest.skip("set SYNAPSE_REAL_PDF=1 to fetch and parse the official PDF")
    doc = fetch_curriculum_pdf(
        workspace_root=tmp_path, url=OFFICIAL_PDF_URL,
    )
    assert doc.http_status == 200
    assert doc.pdf_hash and doc.pdf_bytes > 100_000
    assert doc.extraction_status == "extracted"
    assert doc.page_count >= 100
    assert doc.program and doc.edition == "2025"
    ids = {item.competency_id for item in doc.competencies}
    assert {"fraction_concept", "addition_subtraction", "comparison"} <= ids
    assert all(14 <= item.page <= 17 for item in doc.competencies)
    assert all(item.verified_in_pdf and item.snippet for item in doc.competencies)
    assert doc.rights["training"] == "unverified"
