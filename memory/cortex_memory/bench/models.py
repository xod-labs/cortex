"""The bench's real setups: a model, its window, and a sparse encoder or none (ADR-016 §3.6, §3.9).

Each setup indexes the bench's sections into qdrant, in memory, through the engine's own chunker,
and answers a query with its first sections: a section's chunks are folded to it, and the first k
distinct sections are its hits, as BM25's are. Beside the hits, a setup keeps each chunk's
numbers — ``dense_score``, ``sparse_rank``, ``sparse_score`` — so that the cut of §3.7 can be
swept on them afterwards, without asking again.

Dense vectors are computed once per model and window, sparse ones once per encoder and window:
the setups that share them reuse them.
"""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from cortex_core.vectors import Point, Query

from ..chunking import chunk_section
from ..ids import point_id
from ..qdrant_store import QdrantVectorStore
from .corpus import Key, Section
from .retrievers import Hit

#: Chunks a query reads before folding them to sections: enough for ten distinct sections.
CHUNK_DEPTH = 50


@dataclass(frozen=True)
class Setup:
    model: str
    window: int
    sparse: Optional[str] = None           # "Qdrant/bm25@english", "Qdrant/minicoil-v1", or None

    @property
    def name(self) -> str:
        short = self.model.split("/")[-1]
        return f"{short}@{self.window}" + (f"+{self.sparse.split('/')[-1]}" if self.sparse else "")


@dataclass
class Chunked:
    """A corpus cut by one embedder: the chunks, and the section each belongs to."""
    texts: List[str]
    keys: List[Key]
    dense: List[Tuple[float, ...]] = field(default_factory=list)
    embed_s: float = 0.0


@dataclass
class Asked:
    """One wording asked of a setup: its sections, and the numbers of each chunk hit."""
    sections: List[Key]
    chunks: List[Tuple[Key, float, Optional[int], Optional[float]]]   # key, dense, sparse rank, sparse score
    ms: float


def chunk_corpus(embedder, sections: Sequence[Section]) -> Chunked:
    texts, keys = [], []
    for s in sections:
        for chunk in chunk_section(embedder, s.heading, s.text):
            texts.append(chunk.embedded)
            keys.append(s.key)
    return Chunked(texts, keys)


class Engine:
    """A setup over a qdrant store in memory: a retriever of ``(query, k) → sections``."""

    def __init__(self, setup: Setup, embedder, sparse, chunked: Chunked,
                 sparse_vectors: Optional[List] = None, extra: Optional[Chunked] = None,
                 extra_sparse: Optional[List] = None):
        self.setup = setup
        self.name = setup.name
        self.embedder = embedder
        self.sparse = sparse
        self.store = QdrantVectorStore()
        self.store.ensure_collection("bench", model_id=embedder.model_id, dimension=embedder.dimension,
                                     sparse=sparse is not None)
        self._keys: Dict[str, Key] = {}
        self._add(chunked, sparse_vectors, "bench")
        if extra is not None:                       # a second, unrelated corpus beside it
            self._add(extra, extra_sparse, "extra")
        self.points = self.store.count("bench")
        self.asked: Dict[str, Asked] = {}

    def _add(self, chunked: Chunked, sparse_vectors, source: str) -> None:
        points = []
        seen: Dict[Key, int] = {}
        for i, (text, key, vector) in enumerate(zip(chunked.texts, chunked.keys, chunked.dense)):
            n = seen.get(key, 0)
            seen[key] = n + 1
            pid = point_id(source, "", key[0], key[1], key[2], n)
            self._keys[pid] = key
            points.append(Point(pid, vector, sparse_vectors[i] if sparse_vectors else None,
                                {"source": source, "text": text}))
        self.store.upsert("bench", points)

    def ask(self, query: str) -> Asked:
        if query in self.asked:
            return self.asked[query]
        start = time.perf_counter()
        q = Query(self.embedder.embed_query(query), self.sparse.encode_query(query) if self.sparse else None)
        hits = self.store.search("bench", q, limit=CHUNK_DEPTH)
        ms = (time.perf_counter() - start) * 1000
        sections: List[Key] = []
        chunks = []
        for hit in hits:
            key = self._keys.get(hit.id)
            if key is None:                         # a chunk of the second corpus: never gold
                key = ("<extra>", (hit.id,), 0)
            chunks.append((key, hit.dense_score, hit.sparse_rank, hit.sparse_score))
            if key not in sections:
                sections.append(key)
        asked = Asked(sections, chunks, ms)
        self.asked[query] = asked
        return asked

    def __call__(self, query: str, k: int) -> List[Hit]:
        return [frozenset([key]) for key in self.ask(query).sections[:k]]

    def median_ms(self) -> float:
        times = [a.ms for a in self.asked.values()]
        return statistics.median(times) if times else 0.0

    def close(self) -> None:
        self.store.close()
