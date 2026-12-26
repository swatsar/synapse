"""Unit tests for read-only Cognitive Memory (section 24)."""

from __future__ import annotations

import pytest

from synapse.learning.cognitive_memory import (
    MEMORY_KINDS,
    MEMORY_REQUIRED_FIELDS,
    can_delete_record,
    make_memory_record,
    memory_manifest,
)

pytestmark = pytest.mark.unit


def test_memory_kinds_and_fields():
    for k in (
        "working",
        "episodic",
        "semantic",
        "procedural",
        "research",
        "evolutionary",
        "teacher",
        "development",
    ):
        assert k in MEMORY_KINDS
    for f in (
        "provenance",
        "version",
        "retrieval",
        "semantic_rank",
        "temporal_relevance",
        "user_id",
        "workspace_id",
        "privacy_filtered",
        "deletable",
        "content_hash",
    ):
        assert f in MEMORY_REQUIRED_FIELDS


def _rec(kind="semantic", user="u1", ws="w1", **kw):
    return make_memory_record(
        kind=kind, content_ref="ref", provenance="source", user_id=user, workspace_id=ws, **kw
    )


def test_record_isolated_provenanced_no_secret():
    r = _rec()
    assert r["read_only"] is True and r["stored_safe"] is True
    assert r["provenance"] == "source" and r["version"] == 1 and r["deletable"] is True
    assert r["kind"] in MEMORY_KINDS
    # secret not stored / not safe
    s = _rec(contains_secret=True)
    assert s["contains_secret"] is True and s["stored_safe"] is False
    # unknown kind -> working
    assert _rec(kind="bogus")["kind"] == "working"


def test_manifest_isolation_provenance_secrets():
    good = [_rec(), _rec(kind="episodic")]
    m = memory_manifest(good)
    assert (
        m["n"] == 2
        and m["isolated"] is True
        and not m["secret_violations"]
        and not m["missing_provenance"]
    )
    assert m["by_kind"]["semantic"] == 1 and m["by_kind"]["episodic"] == 1
    # no cross-user/workspace mixing
    mixed = memory_manifest([_rec(user="u1"), _rec(user="u2")])
    assert mixed["isolated"] is False
    assert mixed["users"] == 2
    # secret + missing provenance flagged
    bad = memory_manifest(
        [
            _rec(contains_secret=True),
            make_memory_record(
                kind="research", content_ref="x", provenance="", user_id="u", workspace_id="w"
            ),
        ]
    )
    assert bad["secret_violations"] and bad["missing_provenance"]


def test_deletion_distinguishes_record_vs_weights():
    d = can_delete_record(_rec())
    assert d["record_deletable"] is True and d["removes_from_memory"] is True
    assert d["removes_from_trained_weights"] is False
    assert "no complete-forgetting claim" in d["note"]
