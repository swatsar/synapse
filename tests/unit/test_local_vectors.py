"""Vector and lexical retrieval must survive removal of the Chroma dependency."""

import sys

import pytest

from synapse.memory.vector_store import VectorMemoryStore

pytestmark = pytest.mark.unit


async def test_persistent_cosine_filter_replace_and_delete(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "chromadb", None)
    legacy = tmp_path / "chroma.sqlite3"
    legacy.write_bytes(b"legacy sentinel")
    vectors = {"near": [2.0, 0.0], "far": [0.0, 1.0], "search": [1.0, 0.0]}

    async def embed(self, text):
        return vectors[text]

    monkeypatch.setattr(VectorMemoryStore, "_get_embedding", embed)
    first = VectorMemoryStore(persist_directory=str(tmp_path))
    await first.add_document("near", "a", {"source": "one"})
    await first.add_document("far", "b", {"source": "two"})
    second = VectorMemoryStore(persist_directory=str(tmp_path))
    assert await second.count() == 2
    result = await second.query("search")
    assert [doc["id"] for doc in result] == ["a", "b"]
    assert result[0]["score"] == 1
    assert result[0]["metadata"]["retrieval"] == "vector"
    assert [doc["id"] for doc in await second.query("search", where={"source": "two"})] == ["b"]
    await second.add_document("near", "b")
    assert await second.count() == 2
    assert await second.delete("a")
    assert await VectorMemoryStore(persist_directory=str(tmp_path)).count() == 1
    assert await VectorMemoryStore("other", str(tmp_path)).count() == 0
    assert legacy.read_bytes() == b"legacy sentinel"


async def test_persistent_bm25_filters_before_limiting(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "chromadb", None)

    async def offline(self, text):
        return None

    monkeypatch.setattr(VectorMemoryStore, "_get_embedding", offline)
    first = VectorMemoryStore(persist_directory=str(tmp_path))
    await first.add_document("задача задача", "a", {"group": "other"})
    await first.add_document("задача", "b", {"group": "local"})
    second = VectorMemoryStore(persist_directory=str(tmp_path))
    found = await second.query("задача", limit=1, where={"group": "local"})
    assert [doc["id"] for doc in found] == ["b"]
    assert found[0]["metadata"]["retrieval"] == "keyword"
