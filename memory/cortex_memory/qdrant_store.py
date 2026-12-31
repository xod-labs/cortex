"""The qdrant backend of the `VectorStore` contract (ADR-016 §3.5).

Three modes, one code path: embedded — a folder, in process —, a server, and in memory for tests.
A collection holds two named vectors per point: ``dense`` (cosine) and, when it is hybrid,
``sparse``, with qdrant's IDF modifier, which qdrant applies at query time from the whole
collection. A hybrid search sends both searches in one batch call, filters included, and fuses
their lists here by reciprocal rank, as the reference store does: qdrant's own fusion returns
ranks alone, and a cut needs each list's score (§3.7).

qdrant takes a UUID or an integer for a point's id. The contract's ids are UUIDs (§3.4); any other
string is mapped to a UUID v5 of itself, and kept in the payload under ``_cortex_id``, which no
reader sees.
"""

from __future__ import annotations

import json
import time
import urllib.parse
import uuid
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from cortex_core.vectors import (RRF_K, CollectionInfo, Filter, Hit, Point, Query, SparseVector,
                                 VectorStoreError, cosine, list_depth)

from .transport import header_secret, here, reason

DENSE = "dense"
SPARSE = "sparse"
ID_FIELD = "_cortex_id"
#: Embedded mode searches by brute force, and qdrant warns past this many points (§3.5).
LOCAL_POINTS_MARK = 20_000
#: The payload fields a server indexes; ``source`` is the tenant (§3.4, §3.5).
INDEXED_FIELDS = ("kind", "source", "ref", "class")
_NAMESPACE = uuid.UUID("5d0c4f3e-8a43-5c1b-9a7e-0c0e1d016016")
_PAGE = 256
#: A server lists a collection that is being made before it can read it, and answers 500 meanwhile.
BORN = 10.0


def _models():
    try:
        from qdrant_client import models
    except ImportError as error:                                       # pragma: no cover
        raise VectorStoreError("the qdrant backend needs qdrant-client 1.20.0 or later: "
                               "install xodlabs-cortex-memory") from error
    return models


def qdrant_id(pid: str) -> Tuple[str, bool]:
    """The id qdrant stores for ``pid``, and whether it differs from it."""
    try:
        return str(uuid.UUID(pid)), False
    except ValueError:
        return str(uuid.uuid5(_NAMESPACE, pid)), True


class _Client:
    """A qdrant client whose every failure is a ``VectorStoreError`` (§3.1), naming where and why. Of
    a server's, only what it answered and the system's words: the client's own may quote the key."""

    def __init__(self, make, *, folder: str = "", url: str = "", key: str = ""):
        host = urllib.parse.urlsplit(url).netloc.rpartition("@")[2]
        self._where = f"the qdrant server {host}" if url else f"qdrant's folder {folder}" if folder else "qdrant"
        self._server, self._key = bool(url), key
        self._client = self._call("opening it", make)

    def _call(self, what: str, work, *args, **kwargs):
        try:
            return work(*args, **kwargs)
        except Exception as error:
            failed = VectorStoreError(f"{self._where}: {what} failed — {self._why(error)}")
            failed.status = getattr(error, "status_code", None)
            raise failed from None

    def _why(self, error: Exception) -> str:
        if not self._server:
            return str(error) or type(error).__name__
        status = getattr(error, "status_code", None)
        if status is None:
            return reason(error)
        said = " ".join(error.content.decode("utf-8", "replace").split())
        said = said.replace(self._key, "…") if self._key else said
        return f"it answered {status}" + (f": {said[:200]}" if said else "")

    def __getattr__(self, name):
        found = getattr(self._client, name)
        return (lambda *args, **kwargs: self._call(name, found, *args, **kwargs)) if callable(found) else found


class QdrantVectorStore:
    """A ``VectorStore`` over qdrant: ``path=`` embedded, ``url=`` a server, neither for memory."""

    def __init__(self, *, path: Optional[str] = None, url: Optional[str] = None,
                 api_key: Optional[str] = None, client: Any = None):
        if path and url:
            raise VectorStoreError("a qdrant store is a folder or a server, not both")
        if client is None:
            try:
                from qdrant_client import QdrantClient
            except ImportError as error:                               # pragma: no cover
                raise VectorStoreError("the qdrant backend needs qdrant-client 1.20.0 or later") from error
            if url:
                try:
                    api_key = header_secret(api_key or "", "the qdrant server's key") or None
                except ValueError as error:
                    raise VectorStoreError(str(error)) from None
                # On this machine, no proxy: httpx takes the environment's, whose certificates are kept, and the
                # version check does in a request of its own.
                direct = {"mounts": {"http://": None, "https://": None}, "check_compatibility": False} if here(url) else {}
                client = _Client(lambda: QdrantClient(url=url, api_key=api_key, **direct), url=url, key=api_key or "")
            elif path:
                client = _Client(lambda: QdrantClient(path=path), folder=path)
            else:
                client = _Client(lambda: QdrantClient(":memory:"))
        self.client = client
        self.server = bool(url)
        self.capabilities = frozenset({"hybrid", "payload_index", "server"} if self.server else {"hybrid"})
        self._shape: Dict[str, Tuple[int, bool]] = {}

    def close(self) -> None:
        self.client.close()

    # -- collections ---------------------------------------------------------------------------

    def _meta(self, name: str) -> Optional[Mapping[str, Any]]:
        found = self._read(name)
        return found[0] if found else None

    def _read(self, name: str) -> Optional[Tuple[Mapping[str, Any], Mapping[str, Any]]]:
        """What a collection records, and the payload fields it indexes; ``None`` when there is none."""
        if not self.client.collection_exists(name):
            return None
        until = time.monotonic() + BORN
        while True:
            try:
                info = self.client.get_collection(name)
                break
            except VectorStoreError as error:
                if getattr(error, "status", None) != 500 or time.monotonic() > until:
                    raise
            time.sleep(0.05)
        meta = info.config.metadata or {}
        if "model_id" not in meta:
            raise VectorStoreError(f"collection {name!r} was not made by Cortex: it records no model")
        return meta, info.payload_schema or {}

    def _index(self, name: str, there: Mapping[str, Any], wait: bool) -> None:
        """Index the payload fields a server searches by, but those already ``there``. Embedded mode has
        no use for them, and warns (§3.5)."""
        m = _models()
        for field in (f for f in INDEXED_FIELDS if self.server and f not in there):
            schema = (m.KeywordIndexParams(type=m.KeywordIndexType.KEYWORD, is_tenant=True)
                      if field == "source" else m.PayloadSchemaType.KEYWORD)
            self.client.create_payload_index(name, field, field_schema=schema, wait=wait)

    def ensure_collection(self, name: str, *, model_id: str, dimension: int, sparse: bool) -> None:
        if dimension <= 0:
            raise VectorStoreError(f"collection {name!r}: a dimension is a positive integer, not {dimension}")
        known = self._read(name)
        if known is not None:
            meta, indexed = known
            found = (meta["model_id"], meta["dimension"], meta["sparse"])
            if found != (model_id, dimension, sparse):
                raise VectorStoreError(
                    f"collection {name!r} holds {found[0]} ({found[1]} dimensions, sparse {found[2]}), "
                    f"not {model_id} ({dimension}, sparse {sparse}): vectors of two models are never "
                    "compared — use the model's own collection, or drop this one")
            self._index(name, indexed, wait=False)       # its creation was cut short: it may hold many points
            self._shape[name] = (dimension, sparse)
            return
        m = _models()
        try:
            self.client.create_collection(
                name,
                vectors_config={DENSE: m.VectorParams(size=dimension, distance=m.Distance.COSINE)},
                sparse_vectors_config={SPARSE: m.SparseVectorParams(modifier=m.Modifier.IDF)} if sparse else None,
                metadata={"model_id": model_id, "dimension": dimension, "sparse": sparse})
        except VectorStoreError as error:
            if getattr(error, "status", None) != 409:
                raise
            self.ensure_collection(name, model_id=model_id, dimension=dimension, sparse=sparse)
            return                                       # another process made it meanwhile: as any that exists
        self._index(name, {}, wait=True)
        self._shape[name] = (dimension, sparse)

    def _get(self, name: str) -> Tuple[int, bool]:
        if name not in self._shape:
            meta = self._meta(name)
            if meta is None:
                raise VectorStoreError(f"no collection {name!r}: create it with ensure_collection first")
            self._shape[name] = (meta["dimension"], meta["sparse"])
        return self._shape[name]

    def collections(self) -> List[CollectionInfo]:
        out = []
        for c in sorted(self.client.get_collections().collections, key=lambda c: c.name):
            meta = self.client.get_collection(c.name).config.metadata or {}
            if "model_id" not in meta:
                continue
            out.append(CollectionInfo(c.name, meta["model_id"], meta["dimension"], meta["sparse"],
                                      self.client.count(c.name, exact=True).count))
        return out

    def drop_collection(self, name: str) -> None:
        if self.client.collection_exists(name):
            self.client.delete_collection(name)
        self._shape.pop(name, None)

    # -- filters -------------------------------------------------------------------------------

    @staticmethod
    def _filter(where: Optional[Filter]):
        if where is None:
            return None
        m = _models()
        must = []
        for match in where.must:
            values = match.any_of if match.any_of else (match.value,)
            # One condition per value: qdrant's MatchAny takes strings or integers, never booleans.
            conditions = [m.FieldCondition(key=match.field, match=m.MatchValue(value=v)) for v in values]
            must.append(conditions[0] if len(conditions) == 1 else m.Filter(should=conditions))
        return m.Filter(must=must)

    # -- points --------------------------------------------------------------------------------

    @staticmethod
    def _payload(raw: Optional[Mapping[str, Any]], qid: Any) -> Tuple[str, Dict[str, Any]]:
        payload = dict(raw or {})
        return payload.pop(ID_FIELD, None) or str(qid), payload

    def upsert(self, collection: str, points: Sequence[Point]) -> None:
        dimension, sparse = self._get(collection)
        m = _models()
        structs = []
        for p in points:
            if len(p.dense) != dimension:
                raise VectorStoreError(
                    f"point {p.id}: {len(p.dense)} dimensions, the collection {collection!r} holds {dimension}")
            if p.sparse is not None and not sparse:
                raise VectorStoreError(f"point {p.id}: a sparse vector, in a collection without one")
            try:
                payload = json.loads(json.dumps(dict(p.payload), ensure_ascii=False, allow_nan=False))
            except (TypeError, ValueError) as error:
                raise VectorStoreError(f"point {p.id}: its payload holds a value JSON cannot carry ({error})") from None
            qid, mapped = qdrant_id(p.id)
            if mapped:
                payload[ID_FIELD] = p.id
            vector: Dict[str, Any] = {DENSE: [float(x) for x in p.dense]}
            if p.sparse is not None and p.sparse.indices:
                vector[SPARSE] = m.SparseVector(indices=list(p.sparse.indices), values=list(p.sparse.values))
            structs.append(m.PointStruct(id=qid, vector=vector, payload=payload))
        for start in range(0, len(structs), _PAGE):
            self.client.upsert(collection, structs[start:start + _PAGE], wait=True)

    def _ids(self, collection: str, where: Optional[Filter]) -> Iterator[Tuple[Any, str, Dict[str, Any]]]:
        offset = None
        while True:
            records, offset = self.client.scroll(collection, scroll_filter=self._filter(where), limit=_PAGE,
                                                 offset=offset, with_payload=True, with_vectors=False)
            for r in records:
                pid, payload = self._payload(r.payload, r.id)
                yield r.id, pid, payload
            if offset is None:
                return

    def delete(self, collection: str, *, ids: Sequence[str] = (), where: Optional[Filter] = None) -> int:
        if not ids and where is None:
            raise VectorStoreError("delete names ids, a filter, or both: dropping every point is drop_collection")
        self._get(collection)
        m = _models()
        wanted = {qdrant_id(i)[0] for i in ids}
        if where is None:
            found = [r.id for r in self.client.retrieve(collection, sorted(wanted), with_payload=False)]
        else:
            found = [qid for qid, _, _ in self._ids(collection, where) if not wanted or str(qid) in wanted]
        for start in range(0, len(found), _PAGE):
            self.client.delete(collection, points_selector=m.PointIdsList(points=found[start:start + _PAGE]),
                               wait=True)
        return len(found)

    def count(self, collection: str, where: Optional[Filter] = None) -> int:
        self._get(collection)
        return self.client.count(collection, count_filter=self._filter(where), exact=True).count

    def points(self, collection: str, where: Optional[Filter] = None) -> Iterator[Tuple[str, Mapping[str, Any]]]:
        self._get(collection)
        for _, pid, payload in sorted(self._ids(collection, where), key=lambda item: item[1]):
            yield pid, payload

    def read(self, collection: str, where: Optional[Filter] = None) -> Iterator[Point]:
        self._get(collection)
        offset = None
        while True:
            records, offset = self.client.scroll(collection, scroll_filter=self._filter(where), limit=_PAGE,
                                                 offset=offset, with_payload=True, with_vectors=True)
            for r in records:
                pid, payload = self._payload(r.payload, r.id)
                sparse = r.vector.get(SPARSE)
                yield Point(pid, tuple(float(x) for x in r.vector[DENSE]),
                            sparse and SparseVector(tuple(sparse.indices), tuple(float(x) for x in sparse.values)), payload)
            if offset is None:
                return

    # -- search --------------------------------------------------------------------------------

    def search(self, collection: str, query: Query, *, limit: int, where: Optional[Filter] = None) -> List[Hit]:
        if limit <= 0:
            raise VectorStoreError(f"a search's limit is a positive integer, not {limit}")
        dimension, sparse = self._get(collection)
        if len(query.dense) != dimension:
            raise VectorStoreError(
                f"the query has {len(query.dense)} dimensions, the collection {collection!r} holds {dimension}")
        m = _models()
        flt = self._filter(where)
        dense_q = [float(x) for x in query.dense]
        hybrid = query.sparse is not None and sparse
        depth = list_depth(limit) if hybrid else limit
        requests = [m.QueryRequest(query=dense_q, using=DENSE, filter=flt, limit=depth, with_payload=True)]
        if hybrid:
            if query.sparse.indices:
                requests.append(m.QueryRequest(
                    query=m.SparseVector(indices=list(query.sparse.indices), values=list(query.sparse.values)),
                    using=SPARSE, filter=flt, limit=depth, with_payload=True))
        responses = self.client.query_batch_points(collection, requests)

        payloads: Dict[str, Dict[str, Any]] = {}
        qids: Dict[str, Any] = {}

        def listed(points) -> List[Tuple[str, float]]:
            out = []
            for p in points:
                pid, payload = self._payload(p.payload, p.id)
                payloads[pid], qids[pid] = payload, p.id
                out.append((pid, float(p.score)))
            # Equal scores break ties by id, as the reference store does.
            return sorted(out, key=lambda item: (-item[1], item[0]))

        dense_list = listed(responses[0].points)
        dense = dict(dense_list)
        if not hybrid:
            return [Hit(pid, score, score, None, None, payloads[pid]) for pid, score in dense_list[:limit]]

        sparse_list = [(pid, s) for pid, s in listed(responses[1].points)] if len(responses) > 1 else []
        sparse_list = [(pid, s) for pid, s in sparse_list if s > 0]
        sparse_rank = {pid: rank for rank, (pid, _) in enumerate(sparse_list, start=1)}
        sparse_score = dict(sparse_list)
        fused: Dict[str, float] = {}
        for ranked in (dense_list, sparse_list):
            for rank, (pid, _) in enumerate(ranked, start=1):
                fused[pid] = fused.get(pid, 0.0) + 1.0 / (RRF_K + rank)
        order = sorted(fused, key=lambda pid: (-fused[pid], pid))[:limit]

        # A hit the sparse list alone found has its cosine computed from its stored vector.
        missing = [pid for pid in order if pid not in dense]
        if missing:
            for record in self.client.retrieve(collection, [qids[pid] for pid in missing],
                                               with_payload=True, with_vectors=[DENSE]):
                pid, _ = self._payload(record.payload, record.id)
                vector = record.vector[DENSE] if isinstance(record.vector, dict) else record.vector
                dense[pid] = cosine(dense_q, vector)
        return [Hit(pid, fused[pid], dense[pid], sparse_rank.get(pid), sparse_score.get(pid), payloads[pid])
                for pid in order]
