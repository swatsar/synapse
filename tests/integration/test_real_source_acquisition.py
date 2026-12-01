"""Opt-in real retrieval of the official education program page."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from synapse.learning.source_acquisition import (
    OFFICIAL_URL, SourceAcquisitionError, extract_curriculum,
    fetch_official_source, _validate_url,
)

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_url_allowlist_and_extraction_from_fetched_text():
    with pytest.raises(SourceAcquisitionError):
        _validate_url("http://edsoo.ru/rabochie-programmy/")
    with pytest.raises(SourceAcquisitionError):
        _validate_url("https://evil.example/page")
    sample = (
        "Федеральная рабочая программа по учебному предмету «Математика» базовый уровень\n"
        "Федеральная рабочая программа по учебному предмету «Математика» углублённый уровень\n"
        "Федеральная рабочая программа по учебному предмету «Физика» базовый уровень\n"
    )
    mapping = extract_curriculum(sample)
    assert len(mapping) == 2
    assert {item["level"] for item in mapping} == {"basic", "advanced"}


def test_real_official_source(tmp_path):
    if os.getenv("SYNAPSE_REAL_SOURCE") != "1":
        pytest.skip("set SYNAPSE_REAL_SOURCE=1 to fetch the official source")
    source = fetch_official_source(workspace_root=tmp_path)
    assert source.http_status == 200, source.verification
    assert source.content_hash and source.content_bytes > 1000
    assert source.extraction_status == "extracted"
    assert any("Математика" in item["title"] for item in source.curriculum_mapping)
    assert Path(source.local_path, ).read_bytes().__len__() == source.content_bytes
    assert source.legal_usage["training"] == "unverified"
