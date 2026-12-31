"""The embedded stores: one qdrant folder a collection (ADR-016 §9, 2026-12-29).

qdrant loads every collection of a folder it opens. Each model's therefore has its own under ``index/``,
opened when it is called, and closed once unused: a model at rest costs nothing. ``collection.json``,
beside each, says what it holds while it is closed.

``Folders`` is a ``VectorStore`` over them. One lock each: embedded qdrant is not made for threads, and a
search in one collection does not wait for a write in another.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Set, Tuple

from cortex_core.vectors import CollectionInfo, Filter, Match, VectorStoreError

ABOUT = "collection.json"
OLD = "qdrant"                            # 1.11's one folder, for every collection
BATCH = 256
#: What a server records, by collection: each source, by id and ref, and whether 1.11 wrote it since the copy.
Records = Mapping[str, Mapping[Tuple[str, str], bool]]


class Folder:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.store = None
        self.used = 0.0

    def about(self) -> Optional[dict]:
        """What it says it holds; nothing when qdrant's own folder is not there."""
        if not (self.path / "qdrant").is_dir():
            return None
        try:
            return json.loads((self.path / ABOUT).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def write(self, info: CollectionInfo, points: Optional[int]) -> None:
        """``points`` is none while it is open: a service that was killed leaves it to be counted."""
        about = {"name": info.name, "model_id": info.model_id, "dimension": info.dimension, "sparse": info.sparse,
                 "points": points}
        beside = self.path / f".{ABOUT}"
        beside.write_text(json.dumps(about, indent=2), encoding="utf-8")
        os.replace(beside, self.path / ABOUT)

    def open(self):
        from .qdrant_store import QdrantVectorStore
        if self.store is None:
            (self.path / "qdrant").mkdir(parents=True, exist_ok=True)
            self.store = QdrantVectorStore(path=str(self.path / "qdrant"))
        self.used = time.monotonic()
        return self.store

    def close(self) -> None:
        with self.lock:
            store, self.store = self.store, None
            if store is not None:
                try:
                    for info in store.collections():
                        self.write(info, info.points)
                finally:
                    store.close()


class Folders:
    capabilities = frozenset({"hybrid"})

    def __init__(self, root: Path):
        self.root = root
        self._lock = threading.Lock()
        self._folders: Dict[str, Folder] = {}

    def path(self, collection: str) -> Path:
        """Short, whatever an external model's address is: Windows stops at 260 characters."""
        slug = collection.removeprefix("cortex_documents__")
        return self.root / f"{slug[:40]}-{hashlib.sha256(collection.encode('utf-8')).hexdigest()[:8]}"

    def _at(self, collection: str) -> Folder:
        with self._lock:
            return self._folders.setdefault(collection, Folder(self.path(collection)))

    @contextmanager
    def _held(self, collection: str) -> Iterator[Folder]:
        folder = self._at(collection)
        with folder.lock:
            yield folder

    def together(self, collection: str):
        """Several calls on a collection, with none of another thread's between them."""
        return self._at(collection).lock

    # -- a VectorStore's -----------------------------------------------------------------------

    def ensure_collection(self, name: str, *, model_id: str, dimension: int, sparse: bool) -> None:
        with self._held(name) as folder:
            folder.open().ensure_collection(name, model_id=model_id, dimension=dimension, sparse=sparse)
            folder.write(CollectionInfo(name, model_id, dimension, sparse, 0), None)

    def _call(self, method: str, collection: str, *args, **kwargs):
        with self._held(collection) as folder:
            if folder.store is None:
                about = folder.about()
                if about is None:
                    raise VectorStoreError(f"no collection {collection!r}: create it with ensure_collection first")
                folder.write(CollectionInfo(**about), None)
            result = getattr(folder.open(), method)(collection, *args, **kwargs)
            return list(result) if method in ("points", "read") else result      # read here: it may close after

    def upsert(self, collection, points):
        self._call("upsert", collection, points)

    def search(self, collection, query, *, limit, where=None):
        return self._call("search", collection, query, limit=limit, where=where)

    def delete(self, collection, *, ids=(), where=None):
        return self._call("delete", collection, ids=ids, where=where)

    def count(self, collection, where=None):
        return self._call("count", collection, where)

    def points(self, collection, where=None):
        return self._call("points", collection, where)

    def read(self, collection, where=None):
        return self._call("read", collection, where)

    def collections(self) -> List[CollectionInfo]:
        """What each folder holds; only one left open by a service that was killed is opened to count."""
        found = []
        for path in sorted(self.root.glob(f"*/{ABOUT}")):
            about = Folder(path.parent).about()
            if about is not None and self.path(about["name"]) == path.parent:
                if about["points"] is None:
                    about["points"] = self.count(about["name"])
                found.append(CollectionInfo(**about))
        return sorted(found, key=lambda info: info.name)

    def drop_collection(self, name: str) -> None:
        with self._held(name) as folder:
            folder.close()
            if folder.path.is_dir():
                self._remove(folder.path)

    # -- their life ----------------------------------------------------------------------------

    def rest(self, unused: float) -> None:
        """Close the stores that nothing called for ``unused`` seconds."""
        for folder in list(self._folders.values()):
            with folder.lock:
                if folder.store is not None and time.monotonic() - folder.used >= unused:
                    folder.close()

    def close(self) -> None:
        self.rest(0.0)

    def prepare(self, records: Optional[Records] = None, *, sparse: bool = True, lost=lambda sources: None,
                moved=lambda: None) -> None:
        """Copy the collections of 1.11's one folder, each into its own, vectors included: nothing is
        embedded. Each copy is written beside, then renamed: one cut short is started again. The old folder
        goes once every copy is in place and opens, at once: one found beside the copies is 1.11's, which ran
        again since.

        A server gives its ``records``, and whether hybrid search is on. It is told which sources are ``lost``, so
        to be pushed again, before their text goes, then that everything ``moved``, before the old folder goes.
        Without records, locally, the copies stay as they are: their sources are read again."""
        for left in self.root.glob(".*.copy"):
            shutil.rmtree(left)
        for left in self.root.glob(".*.gone"):
            shutil.rmtree(left, ignore_errors=True)
        if not (self.root / OLD).is_dir():
            return
        from .qdrant_store import QdrantVectorStore
        old = QdrantVectorStore(path=str(self.root / OLD))
        try:
            infos, copied = old.collections(), self.collections()
            before = {info.name: info.sparse for info in copied}
            # On in one of the two, off in the other: a collection holds one kind. 1.11's takes the place of the
            # copy when it is of the kind now set, which a push needs, and when 1.11 recorded something in it.
            differ = {info.name: info.sparse == sparse and any(records.get(info.name, {}).values())
                      for info in infos if records is not None and before.get(info.name, info.sparse) != info.sparse}
            gone = {(name, key[0]) for name, replaced in differ.items() for key, since in records.get(name, {}).items()
                    if since != replaced}
            if gone:
                lost(gone)
            for info in infos:
                place = self._at(info.name)
                if place.about() is None or differ.get(info.name):
                    place.close()
                    self._copy(old, info, place.path)
                elif records is not None and info.name not in differ:
                    self._take(old, info, records.get(info.name, {}))
            for info in copied if records is not None else ():
                self._keep(info.name, {key for key in records.get(info.name, {}) if (info.name, key[0]) not in gone})
        finally:
            old.close()
        for info in infos:
            self.count(info.name)
        moved()
        self._remove(self.root / OLD)

    def _remove(self, path: Path) -> None:
        """At once, by a rename: what is left of a removal cut short is no store, and goes at the next start."""
        gone = self.root / f".{uuid.uuid4().hex[:8]}.gone"
        os.replace(path, gone)
        shutil.rmtree(gone, ignore_errors=True)

    def _take(self, old, info: CollectionInfo, records: Mapping[Tuple[str, str], bool]) -> None:
        """Each source that 1.11 recorded since the copy, in place of the copy's: it records one at the end of
        its push. The others stay: 1.11 started from nothing, and may hold a part of them."""
        for source, ref in (key for key, since in records.items() if since):
            where = Filter((Match("source", source), Match("ref", ref)))
            self.delete(info.name, where=where)
            points = iter(old.read(info.name, where))
            while batch := list(islice(points, BATCH)):
                self.upsert(info.name, batch)

    def _keep(self, name: str, keys: Set[Tuple[str, str]]) -> None:
        """Of a copy, the sources recorded, at their ref: 1.11 may have dropped one, or taken it at another."""
        for source, ref in {(p["source"], p["ref"]) for _, p in self.points(name)} - keys:
            self.delete(name, where=Filter((Match("source", source), Match("ref", ref))))

    def _copy(self, old, info: CollectionInfo, place: Path) -> None:
        beside = Folder(self.root / f".{place.name}.copy")
        store = beside.open()
        try:
            store.ensure_collection(info.name, model_id=info.model_id, dimension=info.dimension, sparse=info.sparse)
            points = iter(old.read(info.name))
            while batch := list(islice(points, BATCH)):
                store.upsert(info.name, batch)
            if store.count(info.name) != info.points:
                raise VectorStoreError(f"{info.name}: its copy does not hold its {info.points} points")
        finally:
            beside.close()
        if place.is_dir():                                     # left by a creation cut short, or replaced
            self._remove(place)
        os.replace(beside.path, place)
