"""Indexing a source into a store, incrementally (ADR-016 §3.4).

A source's files are split into sections; a section whose hash and class did not change is neither
embedded nor written again; the points of a section that is gone — its file removed, or no longer selected
— are deleted. A rebuild drops the source's points first. One collection holds one model's
vectors: ``cortex_documents__<model slug>``.

A read has two steps (§9, 2026-12-29). ``plan`` compares the source with the store, and writes nothing.
``write`` embeds and writes batch by batch, about two seconds each, so that another source's batch can
pass between two. A changed section's old points go in the batch that replaces them; those of a
section that is gone go last.
"""

from __future__ import annotations

import re
import time
from collections import deque
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from typing import Callable, ContextManager, Deque, Dict, List, Optional, Sequence, Tuple

from cortex_core.vectors import Filter, Match, Point, Query, VectorStoreError

from .chunking import Chunk, chunk_section
from .ids import point_id
from .sections import Key, Section, split_sections
from .sources import Selection, Source, Tree, select

BATCH = 64                            # chunks a batch holds at most, but for a section that holds more
FIRST_BATCH = 8                       # while the model's pace is not known
BATCH_SECONDS = 2.0                   # what a batch is cut to, at the pace of the one before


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


@dataclass
class Plan:
    """What a source's read has to write, the store as it was when it was planned."""
    source: Source
    report: Report
    todo: List[Tuple[Section, List[Chunk], List[str]]]   # each section to write, its chunks, the points it replaces
    gone: List[str]                                      # the points of the sections gone from the source
    rebuild: bool = False

    @property
    def total(self) -> int:
        return sum(len(chunks) for _, chunks, _ in self.todo)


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
        self.cut = getattr(embedder, "cut", partial(chunk_section, embedder))      # in the model's process, if any
        self.together = getattr(store, "together", nullcontext)      # one hold of a store that locks each call
        self.pace: Optional[float] = None                            # the last batch's seconds a chunk

    def ensure(self) -> None:
        self.store.ensure_collection(self.collection, model_id=self.embedder.model_id,
                                     dimension=self.embedder.dimension, sparse=self.sparse is not None)

    def held(self, source: Source) -> Dict[Key, Tuple[str, List[str], str]]:
        """The source's sections in the store: their hash, their points' ids and their class. One that
        lacks some of its chunks has no hash: an embedded store writes point by point, and was killed."""
        held: Dict[Key, Tuple[str, List[str], str]] = {}
        chunks: Dict[Key, Optional[int]] = {}
        for pid, payload in self.store.points(self.collection, source_filter(source)):
            key = (payload["path"], tuple(payload["heading"]), payload["occurrence"])
            held.setdefault(key, (payload["hash"], [], payload["class"]))[1].append(pid)
            chunks[key] = payload.get("chunks")                  # none in what 1.11 wrote
        return {key: (found[0] if chunks[key] in (None, len(found[1])) else "", *found[1:])
                for key, found in held.items()}

    def plan(self, source: Source, tree: Tree, *, docs: Optional[Sequence[str]] = None,
             rebuild: bool = False) -> Plan:
        self.ensure()
        selection = select(tree, docs)
        report = Report(source.id, skipped=list(selection.skipped))
        current = sections_of(tree, selection)             # before any write: a file that cannot be read stops here
        held = {} if rebuild else self.held(source)
        todo = []
        for section in current:
            found = held.pop(section.key, None)
            if found and (found[0], found[2]) == (section.hash, section.cls):
                report.unchanged += 1
            else:
                todo.append(self._todo(section, found, report))
        return self._plan(source, report, todo, held, rebuild)

    def plan_listed(self, source: Source, listed: Sequence[Listed]) -> Plan:
        """The plan that brings the source to ``listed``, its full list of sections (a push, §3.4): a
        section whose hash and class the store holds is kept, another must come with its text, one not
        listed is deleted. Raises ``MissingText`` when a text is missing."""
        self.ensure()
        report = Report(source.id)
        held = self.held(source)
        todo = []
        seen = set()
        for item in listed:
            if item.key in seen:
                raise VectorStoreError(f"{item.path}: section {list(item.heading)} #{item.occurrence} is listed twice")
            seen.add(item.key)
            found = held.pop(item.key, None)
            if found and (found[0], found[2]) == (item.hash, item.cls):
                report.unchanged += 1
                continue
            if item.text is None:
                raise MissingText(f"{item.path}: the store holds no {item.cls} section of hash {item.hash[:12]}, "
                                  "and its text was not sent — read the list again")
            section = Section(item.path, tuple(item.heading), item.occurrence, item.text, item.cls)
            todo.append(self._todo(section, found, report))
        return self._plan(source, report, todo, held)

    def _todo(self, section: Section, found, report: Report) -> Tuple[Section, List[Chunk], List[str]]:
        if found:
            report.updated += 1
        else:
            report.added += 1
        return section, self.cut(section.heading, section.text), found[1] if found else []

    @staticmethod
    def _plan(source: Source, report: Report, todo, left, rebuild: bool = False) -> Plan:
        report.deleted = len(left)                         # sections gone from the source
        return Plan(source, report, todo, [pid for _, ids, _ in left.values() for pid in ids], rebuild)

    def index(self, source: Source, tree: Tree, *, docs: Optional[Sequence[str]] = None,
              rebuild: bool = False) -> Report:
        return self.write(self.plan(source, tree, docs=docs, rebuild=rebuild))

    def write(self, plan: Plan, *, turn: Callable[[int], ContextManager] = lambda left: nullcontext(),
              progress: Optional[Callable[[int, int], None]] = None) -> Report:
        """Apply a plan, each batch in a ``turn`` of its own, asked with the chunks left to write. A
        batch holds whole sections, and a section missing some of its chunks is written again (``held``):
        one cut short leaves nothing that a next read does not put right."""
        total, done = plan.total, 0
        tell = progress or (lambda done, total: None)
        tell(done, total)
        if plan.rebuild:
            with turn(total):
                self.store.delete(self.collection, where=source_filter(plan.source))
        now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        todo = deque(plan.todo)
        while todo:
            with turn(total - done):
                batch = self._batch(todo)
                size = sum(len(chunks) for _, chunks, _ in batch)
                began = time.monotonic()
                self._replace(plan.source, batch, now)
                self.pace = (time.monotonic() - began) / size
            done += size
            tell(done, total)
        if plan.gone:
            with turn(0):
                self.store.delete(self.collection, ids=plan.gone)
        plan.report.chunks = total
        return plan.report

    def _batch(self, todo: Deque) -> list:
        """The next sections to write, about ``BATCH_SECONDS`` of them: one at least, however long."""
        room = FIRST_BATCH if self.pace is None else BATCH_SECONDS / max(self.pace, BATCH_SECONDS / BATCH)
        batch = [todo.popleft()]
        size = len(batch[0][1])
        while todo and size + len(todo[0][1]) <= room:
            batch.append(todo.popleft())
            size += len(batch[-1][1])
        return batch

    def _replace(self, source: Source, batch: list, now: str) -> None:
        """Embed a batch, then put it in the place of the points it replaces."""
        rows = [(section, chunk, len(chunks)) for section, chunks, _ in batch for chunk in chunks]
        texts = [chunk.embedded for _, chunk, _ in rows]
        dense = self.embedder.embed_documents(texts)
        sparse = self.sparse.encode_documents(texts) if self.sparse else [None] * len(rows)
        points = []
        for (section, chunk, count), vector, sparse_vector in zip(rows, dense, sparse):
            payload = {
                "kind": "document", "source": source.id, "ref": source.ref, "class": section.cls,
                "path": section.path, "heading": list(section.heading), "occurrence": section.occurrence,
                "chunk": chunk.index, "chunks": count, "text": chunk.text, "spec_version": source.spec_version,
                "hash": section.hash, "indexed_at": now,
            }
            points.append(Point(point_id(source.id, source.ref, section.path, section.heading,
                                         section.occurrence, chunk.index), vector, sparse_vector, payload))
        old = [pid for _, _, ids in batch for pid in ids]
        with self.together(self.collection):                                  # no search between the two finds neither
            if old:
                self.store.delete(self.collection, ids=old)
            self.store.upsert(self.collection, points)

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
