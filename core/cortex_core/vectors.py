"""The memory engine's two interfaces, and the reference store that specifies them (ADR-016 §3.1, §3.2).

A ``VectorStore`` keeps points — a dense vector, an optional sparse one, a JSON payload — and
searches them; an ``Embedder`` turns text into dense vectors, a ``SparseEncoder`` into sparse ones.
They stay at the common denominator of vector stores: upsert, search, delete, count, list, read, and a
filter of equalities. What only some backends do sits behind ``capabilities``.

``InMemoryVectorStore`` is the specification in code: pure Python, brute-force cosine, hybrid
search fused by reciprocal rank. Every behaviour the contract suite checks, it has.

Standard library only, like the rest of the core (ADR-007 §3.3). ``cortex_core/__init__.py`` does
not import this module: the ``cortex`` command never loads it.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Mapping, Optional, Protocol, Sequence, Tuple, Union, runtime_checkable

__all__ = [
    "CollectionInfo",
    "Embedder",
    "Filter",
    "Hit",
    "InMemoryVectorStore",
    "Match",
    "Point",
    "Query",
    "RRF_K",
    "SparseEncoder",
    "SparseVector",
    "VectorStore",
    "VectorStoreError",
    "list_depth",
]

Scalar = Union[str, int, bool]

#: Reciprocal-rank fusion's constant: a hit's fused score is the sum, over the lists it is in, of
#: ``1 / (RRF_K + rank)``. Pinned by the contract suite (ADR-016 §3.1).
RRF_K = 60


def list_depth(limit: int) -> int:
    """How deep each list of a hybrid search goes before the fusion: ``4 × limit``, at least 50."""
    return max(4 * limit, 50)


class VectorStoreError(Exception):
    """The one error a store raises: its message names what failed and what to do."""


@dataclass(frozen=True)
class SparseVector:
    indices: Tuple[int, ...]
    values: Tuple[float, ...]

    def __post_init__(self) -> None:
        if len(self.indices) != len(self.values):
            raise VectorStoreError("a sparse vector needs as many values as indices")
        if len(set(self.indices)) != len(self.indices):
            raise VectorStoreError("a sparse vector's indices must be distinct")


@dataclass(frozen=True)
class Point:
    id: str                          # a UUID, deterministic (ADR-016 §3.4)
    dense: Tuple[float, ...]
    sparse: Optional[SparseVector]
    payload: Mapping[str, Any]       # JSON values only


@dataclass(frozen=True)
class Query:
    dense: Tuple[float, ...]
    sparse: Optional[SparseVector] = None


@dataclass(frozen=True)
class Match:
    """``field == value``, or ``field`` in ``any_of``: exactly one of the two is set. ``value`` is
    ``None`` when ``any_of`` is used, and never means null."""
    field: str
    value: Optional[Scalar] = None
    any_of: Tuple[Scalar, ...] = ()

    def __post_init__(self) -> None:
        if (self.value is None) == (not self.any_of):
            raise VectorStoreError(f"a match on {self.field!r} sets `value` or `any_of`, exactly one")

    def holds(self, payload: Mapping[str, Any]) -> bool:
        if self.field not in payload:
            return False
        found = payload[self.field]
        wanted = self.any_of if self.any_of else (self.value,)
        return any(type(found) is type(w) and found == w for w in wanted)


@dataclass(frozen=True)
class Filter:
    """Every match holds."""
    must: Tuple[Match, ...]

    def holds(self, payload: Mapping[str, Any]) -> bool:
        return all(m.holds(payload) for m in self.must)


@dataclass(frozen=True)
class CollectionInfo:
    name: str
    model_id: str
    dimension: int
    sparse: bool
    points: int


@dataclass(frozen=True)
class Hit:
    id: str
    score: float                     # higher is closer; fused when the query is hybrid
    dense_score: float               # the cosine similarity to the query, on every hit
    sparse_rank: Optional[int]       # the rank in the sparse list, from 1; None when not in it, or the query is dense
    sparse_score: Optional[float]    # the score in that list, as the store ranked it; None with sparse_rank
    payload: Mapping[str, Any]       # the chunk's text is its "text" field


@runtime_checkable
class Embedder(Protocol):
    model_id: str                    # stable and versioned: "fastembed:<model>", "openai-compatible:<host>/<model>"
    dimension: int
    window: int                      # the tokens a chunk may hold: at most where the model truncates, chosen by the bench
    reserved: int                    # tokens the model adds to every document — special tokens, its prefix — or spares

    def count(self, text: str) -> int: ...                           # tokens, as the model counts them, special tokens left out
    def split(self, text: str, *, budget: int, overlap: int) -> List[str]: ...   # pieces of at most `budget` tokens
    def embed_documents(self, texts: Sequence[str]) -> List[Tuple[float, ...]]: ...
    def embed_query(self, text: str) -> Tuple[float, ...]: ...


@runtime_checkable
class SparseEncoder(Protocol):
    model_id: str

    def encode_documents(self, texts: Sequence[str]) -> List[SparseVector]: ...
    def encode_query(self, text: str) -> SparseVector: ...


@runtime_checkable
class VectorStore(Protocol):
    capabilities: frozenset          # "hybrid", "payload_index", "server" …

    def ensure_collection(self, name: str, *, model_id: str, dimension: int, sparse: bool) -> None: ...
    def upsert(self, collection: str, points: Sequence[Point]) -> None: ...
    def search(self, collection: str, query: Query, *, limit: int, where: Optional[Filter] = None) -> List[Hit]: ...
    def delete(self, collection: str, *, ids: Sequence[str] = (), where: Optional[Filter] = None) -> int: ...
    def count(self, collection: str, where: Optional[Filter] = None) -> int: ...
    def points(self, collection: str, where: Optional[Filter] = None) -> Iterator[Tuple[str, Mapping[str, Any]]]: ...
    # Whole points, as `upsert` takes them, in no promised order: another store is filled with no embedding.
    # A dense vector keeps its direction, all that a cosine reads; an empty sparse one may come back as None.
    def read(self, collection: str, where: Optional[Filter] = None) -> Iterator[Point]: ...
    def collections(self) -> List[CollectionInfo]: ...
    def drop_collection(self, name: str) -> None: ...


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """The cosine similarity of two vectors; 0 when either is zero."""
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def idf(points: int, holding: int) -> float:
    """The inverse document frequency of a term ``holding`` points of ``points`` carry — BM25's,
    as qdrant's IDF modifier computes it at query time, from the whole collection."""
    return math.log((points - holding + 0.5) / (holding + 0.5) + 1.0)


@dataclass
class _Collection:
    model_id: str
    dimension: int
    sparse: bool
    points: Dict[str, Point] = field(default_factory=dict)


class InMemoryVectorStore:
    """The reference store (ADR-016 §3.2): every behaviour of the contract, nothing more."""

    capabilities = frozenset({"hybrid"})

    def __init__(self) -> None:
        self._collections: Dict[str, _Collection] = {}

    # -- collections ---------------------------------------------------------------------------

    def ensure_collection(self, name: str, *, model_id: str, dimension: int, sparse: bool) -> None:
        if dimension <= 0:
            raise VectorStoreError(f"collection {name!r}: a dimension is a positive integer, not {dimension}")
        found = self._collections.get(name)
        if found is None:
            self._collections[name] = _Collection(model_id, dimension, sparse)
            return
        if (found.model_id, found.dimension, found.sparse) != (model_id, dimension, sparse):
            raise VectorStoreError(
                f"collection {name!r} holds {found.model_id} ({found.dimension} dimensions, sparse {found.sparse}), "
                f"not {model_id} ({dimension}, sparse {sparse}): vectors of two models are never compared — "
                "use the model's own collection, or drop this one")

    def _get(self, name: str) -> _Collection:
        try:
            return self._collections[name]
        except KeyError:
            raise VectorStoreError(f"no collection {name!r}: create it with ensure_collection first") from None

    def collections(self) -> List[CollectionInfo]:
        return [CollectionInfo(n, c.model_id, c.dimension, c.sparse, len(c.points))
                for n, c in sorted(self._collections.items())]

    def drop_collection(self, name: str) -> None:
        self._collections.pop(name, None)

    # -- points --------------------------------------------------------------------------------

    def upsert(self, collection: str, points: Sequence[Point]) -> None:
        col = self._get(collection)
        for p in points:
            if len(p.dense) != col.dimension:
                raise VectorStoreError(
                    f"point {p.id}: {len(p.dense)} dimensions, the collection {collection!r} holds {col.dimension}")
            if p.sparse is not None and not col.sparse:
                raise VectorStoreError(f"point {p.id}: a sparse vector, in a collection without one")
            try:
                payload = json.loads(json.dumps(dict(p.payload), ensure_ascii=False, allow_nan=False))
            except (TypeError, ValueError) as error:
                raise VectorStoreError(f"point {p.id}: its payload holds a value JSON cannot carry ({error})") from None
            col.points[p.id] = Point(p.id, tuple(float(x) for x in p.dense), p.sparse, payload)

    def _selected(self, col: _Collection, where: Optional[Filter]) -> List[Point]:
        return [p for _, p in sorted(col.points.items()) if where is None or where.holds(p.payload)]

    def delete(self, collection: str, *, ids: Sequence[str] = (), where: Optional[Filter] = None) -> int:
        if not ids and where is None:
            raise VectorStoreError("delete names ids, a filter, or both: dropping every point is drop_collection")
        col = self._get(collection)
        wanted = set(ids)
        doomed = [p.id for p in self._selected(col, where) if not wanted or p.id in wanted]
        for pid in doomed:
            del col.points[pid]
        return len(doomed)

    def count(self, collection: str, where: Optional[Filter] = None) -> int:
        return len(self._selected(self._get(collection), where))

    def points(self, collection: str, where: Optional[Filter] = None) -> Iterator[Tuple[str, Mapping[str, Any]]]:
        for p in self._selected(self._get(collection), where):
            yield p.id, p.payload

    def read(self, collection: str, where: Optional[Filter] = None) -> Iterator[Point]:
        yield from self._selected(self._get(collection), where)

    # -- search --------------------------------------------------------------------------------

    def _sparse_scores(self, col: _Collection, candidates: List[Point], query: SparseVector) -> Dict[str, float]:
        everyone = [p for p in col.points.values() if p.sparse is not None]
        weights: Dict[int, float] = {}
        for index, value in zip(query.indices, query.values):
            holding = sum(1 for p in everyone if index in p.sparse.indices)
            if holding:
                weights[index] = value * idf(len(everyone), holding)
        scores: Dict[str, float] = {}
        for p in candidates:
            if p.sparse is None:
                continue
            total = sum(weights.get(i, 0.0) * v for i, v in zip(p.sparse.indices, p.sparse.values))
            if total > 0:
                scores[p.id] = total
        return scores

    def search(self, collection: str, query: Query, *, limit: int, where: Optional[Filter] = None) -> List[Hit]:
        if limit <= 0:
            raise VectorStoreError(f"a search's limit is a positive integer, not {limit}")
        col = self._get(collection)
        if len(query.dense) != col.dimension:
            raise VectorStoreError(
                f"the query has {len(query.dense)} dimensions, the collection {collection!r} holds {col.dimension}")
        candidates = self._selected(col, where)
        dense = {p.id: cosine(query.dense, p.dense) for p in candidates}
        by_id = {p.id: p for p in candidates}
        dense_list = sorted(dense, key=lambda pid: (-dense[pid], pid))
        if query.sparse is None or not col.sparse:
            return [Hit(pid, dense[pid], dense[pid], None, None, by_id[pid].payload) for pid in dense_list[:limit]]

        depth = list_depth(limit)
        sparse = self._sparse_scores(col, candidates, query.sparse)
        sparse_list = sorted(sparse, key=lambda pid: (-sparse[pid], pid))[:depth]
        sparse_rank = {pid: rank for rank, pid in enumerate(sparse_list, start=1)}
        fused: Dict[str, float] = {}
        for ranked in (dense_list[:depth], sparse_list):
            for rank, pid in enumerate(ranked, start=1):
                fused[pid] = fused.get(pid, 0.0) + 1.0 / (RRF_K + rank)
        order = sorted(fused, key=lambda pid: (-fused[pid], pid))[:limit]
        return [Hit(pid, fused[pid], dense[pid], sparse_rank.get(pid),
                    sparse[pid] if pid in sparse_rank else None, by_id[pid].payload)
                for pid in order]
