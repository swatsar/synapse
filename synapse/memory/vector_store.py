"""Local semantic memory with cosine retrieval and BM25 fallback.

Persistent collections use a dedicated SQLite file. Existing third-party
indexes are never opened, converted or overwritten by this implementation.
"""

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"
logger = logging.getLogger(__name__)

_WORD_RE = re.compile(r"[^\W_]+")


def _tokenize(text: str) -> list[str]:
    """Lowercase word tokenizer used by the BM25 fallback."""
    return _WORD_RE.findall(text.lower())


class _BM25Index:
    """In-memory BM25 index — the honest retrieval fallback."""

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self._k1 = k1
        self._b = b
        self._docs: dict[str, list[str]] = {}
        self._doc_freq: dict[str, int] = {}
        self._total_len = 0

    def add(self, doc_id: str, text: str) -> None:
        terms = _tokenize(text)
        if doc_id in self._docs:
            self.remove(doc_id)
        self._docs[doc_id] = terms
        self._total_len += len(terms)
        for term in set(terms):
            self._doc_freq[term] = self._doc_freq.get(term, 0) + 1

    def remove(self, doc_id: str) -> bool:
        terms = self._docs.pop(doc_id, None)
        if terms is None:
            return False
        self._total_len -= len(terms)
        for term in set(terms):
            count = self._doc_freq.get(term, 0)
            if count <= 1:
                self._doc_freq.pop(term, None)
            else:
                self._doc_freq[term] = count - 1
        return True

    def __len__(self) -> int:
        return len(self._docs)

    def search(self, query: str, limit: int = 5) -> list[tuple[str, float]]:
        """Return (doc_id, score) pairs ranked by BM25 relevance."""
        n_docs = len(self._docs)
        if n_docs == 0:
            return []
        avgdl = self._total_len / n_docs if n_docs else 0.0
        query_terms = _tokenize(query)
        if not query_terms:
            return []

        scores: dict[str, float] = {}
        for term in query_terms:
            df = self._doc_freq.get(term, 0)
            if df == 0:
                continue
            idf = math.log(1 + (n_docs - df + 0.5) / (df + 0.5))
            for doc_id, terms in self._docs.items():
                tf = terms.count(term)
                if tf == 0:
                    continue
                denom = tf + self._k1 * (
                    1 - self._b + self._b * (len(terms) / avgdl if avgdl else 0.0)
                )
                scores[doc_id] = scores.get(doc_id, 0.0) + idf * (tf * (self._k1 + 1)) / denom

        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        return ranked[:limit]


def _unit_vector(values: list[float] | None) -> list[float] | None:
    if not values:
        return None
    length = math.hypot(*values)
    if not math.isfinite(length) or length == 0:
        return None
    return [float(v) / length for v in values]


class VectorMemoryStore:
    """Local document store for small collections.

    A query uses real embeddings from the configured model when available.
    Keyword results are marked explicitly. Filters match metadata by equality.
    """

    protocol_version: str = PROTOCOL_VERSION

    def __init__(
        self,
        collection_name: str = "synapse_memory",
        persist_directory: str | None = None,
        embedding_model: str = "text-embedding-3-small",
    ):
        self.collection_name = collection_name
        self.persist_directory = persist_directory
        self.embedding_model = embedding_model
        self._documents: dict[str, tuple[str, dict, list[float] | None, str]] = {}
        self._path = (
            Path(persist_directory) / "synapse_vectors.sqlite3" if persist_directory else None
        )
        self._semantic = False
        if self._path and (self._path.parent / "chroma.sqlite3").exists():
            logger.warning(
                "Legacy Chroma index preserved. Re-index source documents for local search."
            )

    @contextmanager
    def _database(self):
        if self._path is None:
            raise RuntimeError("Persistence is not configured")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._path, timeout=10)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS vectors ("
                "collection TEXT, doc_id TEXT, text TEXT, metadata TEXT, embedding TEXT, "
                "model TEXT, PRIMARY KEY (collection, doc_id))"
            )
            yield db

    def _rows(self):
        if self._path is None:
            return dict(self._documents)
        with self._database() as db:
            return {
                key: (text, json.loads(meta), json.loads(vector), model)
                for key, text, meta, vector, model in db.execute(
                    "SELECT doc_id, text, metadata, embedding, model FROM vectors "
                    "WHERE collection=? ORDER BY rowid",
                    (self.collection_name,),
                )
            }

    async def _get_embedding(self, text: str) -> list[float] | None:
        if self.embedding_model == "text-embedding-3-small" and not os.getenv("OPENAI_API_KEY"):
            return None
        try:
            import litellm

            response = await litellm.aembedding(model=self.embedding_model, input=[text])
            return list(response.data[0]["embedding"])
        except Exception as exc:
            logger.debug("Embedding backend unavailable (%s)", type(exc).__name__)
            return None

    async def add_document(
        self, text: str, doc_id: str | None = None, metadata: dict | None = None
    ) -> str:
        doc_id = doc_id or hashlib.sha256(f"{text}{time.time()}".encode()).hexdigest()[:16]
        meta = {
            "timestamp": datetime.now(UTC).isoformat(),
            "protocol_version": PROTOCOL_VERSION,
            **(metadata or {}),
        }
        vector = _unit_vector(await self._get_embedding(text))
        if self._path is None:
            self._documents[doc_id] = (text, meta, vector, self.embedding_model)
        else:
            with self._database() as db:
                db.execute(
                    "INSERT OR REPLACE INTO vectors "
                    "(collection, doc_id, text, metadata, embedding, model) VALUES (?,?,?,?,?,?)",
                    (
                        self.collection_name,
                        doc_id,
                        text,
                        json.dumps(meta, allow_nan=False),
                        json.dumps(vector, allow_nan=False),
                        self.embedding_model,
                    ),
                )
        self._semantic = vector is not None
        return doc_id

    async def query(
        self, query_text: str, limit: int = 5, where: dict | None = None
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        rows = {
            key: row
            for key, row in self._rows().items()
            if all(k in row[1] and row[1][k] == v for k, v in (where or {}).items())
        }
        if not rows:
            return []
        query = None
        if any(v and m == self.embedding_model for _, _, v, m in rows.values()):
            query = _unit_vector(await self._get_embedding(query_text))

        scores = []
        index = _BM25Index()
        for key, (text, _, vector, model) in rows.items():
            if query and vector and model == self.embedding_model and len(vector) == len(query):
                scores.append((key, math.fsum(a * b for a, b in zip(query, vector)), "vector"))
            else:
                index.add(key, text)
        self._semantic = bool(scores)
        scores.sort(key=lambda row: row[1], reverse=True)
        # Cosine and BM25 scores use different scales. Fill remaining slots
        # with lexical results without comparing the two metrics.
        if len(scores) < limit:
            scores.extend((key, score, "keyword") for key, score in index.search(query_text, limit))
        return [
            {
                "id": key,
                "text": rows[key][0],
                "metadata": {**rows[key][1], "retrieval": mode},
                "score": round(score, 4),
                "protocol_version": PROTOCOL_VERSION,
            }
            for key, score, mode in scores[:limit]
        ]

    async def delete(self, doc_id: str) -> bool:
        if self._path is None:
            return self._documents.pop(doc_id, None) is not None
        with self._database() as db:
            return (
                db.execute(
                    "DELETE FROM vectors WHERE collection=? AND doc_id=?",
                    (self.collection_name, doc_id),
                ).rowcount
                == 1
            )

    async def count(self) -> int:
        if self._path is None:
            return len(self._documents)
        with self._database() as db:
            return db.execute(
                "SELECT COUNT(*) FROM vectors WHERE collection=?", (self.collection_name,)
            ).fetchone()[0]

    def get_stats(self) -> dict[str, Any]:
        return {
            "collection": self.collection_name,
            "backend": "sqlite" if self._path else "memory",
            "semantic_retrieval": self._semantic,
            "protocol_version": PROTOCOL_VERSION,
        }
