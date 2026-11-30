"""Indexing a source into a store, incrementally (ADR-016 §3.4).

A source's files are split into sections; a section whose hash did not change is neither embedded
nor written again; the points of a section that is gone — its file removed, or no longer selected
— are deleted. A rebuild drops the source's points first. One collection holds one model's
vectors: ``cortex_documents__<model slug>``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from cortex_core.vectors import Filter, Match, Point, Query, VectorStoreError

from .chunking import chunk_section
from .ids import point_id
from .sections import Key, Section, split_sections
from .sources import Selection, Source, Tree, select

BATCH = 64


def collection_name(model_id: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", model_id.lower()).strip("_")
    return f"cortex_documents__{slug}"


def source_filter(source: Source) -> Filter:
    return Filter((Match("source", source.id), Match("ref", source.ref)))


@dataclass
class Report:
    source: str
    added: int = 0                 # sections new to the store
    updated: int = 0               # sections whose text changed
    unchanged: int = 0
    deleted: int = 0               # sections gone
    chunks: int = 0                # chunks embedded
    skipped: List[Tuple[str, str]] = field(default_factory=list)   # layer files an unmarked root skipped, and why


@dataclass(frozen=True)
class Listed:
    """A section as a push lists it: its key, class and hash, and its text when the store lacks it."""
    path: str
    heading: Tuple[str, ...]
    occurrence: int
    cls: str
    hash: str
    text: Optional[str] = None

    @property
    def key(self) -> Key:
        return (self.path, self.heading, self.occurrence)


class MissingText(VectorStoreError):
    """A listed section whose hash the store does not hold, sent without its text."""


def sections_of(tree: Tree, selection: Selection) -> List[Section]:
    found: List[Section] = []
    for path, cls in selection.files:
        found.extend(split_sections(path, tree.text(path), cls))
    return found


class Indexer:
    def __init__(self, store, embedder, sparse=None):
        self.store = store
        self.embedder = embedder
        self.sparse = sparse if sparse is not None and "hybrid" in store.capabilities else None
        self.collection = collection_name(embedder.model_id)

    def ensure(self) -> None:
        self.store.ensure_collection(self.collection, model_id=self.embedder.model_id,
                                     dimension=self.embedder.dimension, sparse=self.sparse is not None)

    def existing(self, source: Source) -> Dict[Key, Tuple[str, List[str]]]:
        """The source's sections in the store: their hash and their points' ids."""
        held: Dict[Key, Tuple[str, List[str]]] = {}
        for pid, payload in self.store.points(self.collection, source_filter(source)):
            key = (payload["path"], tuple(payload["heading"]), payload["occurrence"])
            digest, ids = held.get(key, (payload["hash"], []))
            ids.append(pid)
            held[key] = (digest, ids)
        return held

    def index(self, source: Source, tree: Tree, *, docs: Optional[Sequence[str]] = None,
              rebuild: bool = False) -> Report:
        self.ensure()
        selection = select(tree, docs)
        report = Report(source.id, skipped=list(selection.skipped))
        if rebuild:
            self.store.delete(self.collection, where=source_filter(source))
        held = {} if rebuild else self.existing(source)
        current = sections_of(tree, selection)

        doomed: List[str] = []
        todo: List[Section] = []
        for section in current:
            found = held.pop(section.key, None)
            if found and found[0] == section.hash:
                report.unchanged += 1
                continue
            if found:
                doomed.extend(found[1])
                report.updated += 1
            else:
                report.added += 1
            todo.append(section)
        for _, ids in held.values():                       # sections gone from the source
            doomed.extend(ids)
            report.deleted += 1
        if doomed:
            self.store.delete(self.collection, ids=doomed)
        report.chunks = self._write(source, todo)
        return report

    def apply(self, source: Source, listed: Sequence[Listed],
              progress: Optional[Callable[[int, int], None]] = None) -> Report:
        """Bring the source to ``listed``, its full list of sections (a push, §3.4): a section whose
        hash the store holds is kept, one it lacks must come with its text, one not listed is
        deleted. Raises ``MissingText`` before writing anything."""
        self.ensure()
        report = Report(source.id)
        held = self.existing(source)
        todo: List[Section] = []
        doomed: List[str] = []
        seen = set()
        for item in listed:
            if item.key in seen:
                raise VectorStoreError(f"{item.path}: section {list(item.heading)} #{item.occurrence} is listed twice")
            seen.add(item.key)
            found = held.pop(item.key, None)
            if found and found[0] == item.hash:
                report.unchanged += 1
                continue
            if item.text is None:
                raise MissingText(f"{item.path}: the store holds no section of hash {item.hash[:12]}, "
                                  "and its text was not sent — read the list again")
            if found:
                doomed.extend(found[1])
                report.updated += 1
            else:
                report.added += 1
            todo.append(Section(item.path, tuple(item.heading), item.occurrence, item.text, item.cls))
        for _, ids in held.values():
            doomed.extend(ids)
            report.deleted += 1
        if doomed:
            self.store.delete(self.collection, ids=doomed)
        report.chunks = self._write(source, todo, progress)
        return report

    def _write(self, source: Source, sections: Sequence[Section],
               progress: Optional[Callable[[int, int], None]] = None) -> int:
        """Embed and upsert, whole sections to a batch: a write cut short leaves no section half
        written, so that a section whose hash the store holds has all its chunks."""
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        groups: List[List[Tuple[Section, int, str, str]]] = []
        for section in sections:
            groups.append([(section, chunk.index, chunk.text, chunk.embedded)
                           for chunk in chunk_section(self.embedder, section.heading, section.text)])
        batches: List[List[Tuple[Section, int, str, str]]] = []
        for group in groups:
            if batches and len(batches[-1]) + len(group) <= BATCH:
                batches[-1].extend(group)
            else:
                batches.append(list(group))
        total = sum(len(g) for g in groups)
        done = 0
        for batch in batches:
            if not batch:
                continue
            texts = [embedded for _, _, _, embedded in batch]
            dense = self.embedder.embed_documents(texts)
            sparse = self.sparse.encode_documents(texts) if self.sparse else [None] * len(batch)
            points = []
            for (section, index, text, _), vector, sparse_vector in zip(batch, dense, sparse):
                payload = {
                    "kind": "document", "source": source.id, "ref": source.ref, "class": section.cls,
                    "path": section.path, "heading": list(section.heading), "occurrence": section.occurrence,
                    "chunk": index, "text": text, "spec_version": source.spec_version,
                    "hash": section.hash, "indexed_at": now,
                }
                points.append(Point(point_id(source.id, source.ref, section.path, section.heading,
                                             section.occurrence, index), vector, sparse_vector, payload))
            self.store.upsert(self.collection, points)
            done += len(batch)
            if progress:
                progress(done, total)
        return total

    def search(self, text: str, sources: Sequence[Source], *, limit: int = 8,
               classes: Sequence[str] = ()) -> list:
        """The hits of ``text`` among ``sources``' points, as the store ranks them."""
        if not sources:
            raise VectorStoreError("a search names the sources to search in")
        must = [Match("source", any_of=tuple(sorted({s.id for s in sources}))),
                Match("ref", any_of=tuple(sorted({s.ref for s in sources})))]
        if classes:
            must.append(Match("class", any_of=tuple(classes)))
        query = Query(self.embedder.embed_query(text), self.sparse.encode_query(text) if self.sparse else None)
        return self.store.search(self.collection, query, limit=limit, where=Filter(tuple(must)))
