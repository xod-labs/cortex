"""Who writes the store, and when (ADR-016 §9, 2026-12-29): sources are read side by side, and take
turns to embed and write, batch by batch; a drop waits for them to end, and has the store alone.
"""

from __future__ import annotations

import heapq
import itertools
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator, List, Optional, Tuple

from .indexer import Report
from .models import Model
from .sources import Source

REREAD, FIRST_READ = 0, 1             # whose batch passes first


class Turns:
    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._waiting: List[Tuple[Tuple[int, int], int]] = []     # a heap: whose batch is next
        self._numbers = itertools.count()                         # the first come, of two alike
        self._taken = False
        self._writers = 0
        self._dropping = False
        self._closed = False

    @contextmanager
    def writing(self) -> Iterator[None]:
        """While a source is read or pushed, from its first look at the store to its last write."""
        with self._changed:
            self._changed.wait_for(lambda: not self._dropping)
            self._writers += 1
        try:
            yield
        finally:
            with self._changed:
                self._writers -= 1
                self._changed.notify_all()

    @contextmanager
    def batch(self, rank: Tuple[int, int]) -> Iterator[None]:
        """One batch, once none of a lower rank waits. The rank: ``REREAD`` or ``FIRST_READ``, then the
        chunks left to write."""
        with self._changed:
            ticket = (rank, next(self._numbers))
            heapq.heappush(self._waiting, ticket)
            self._changed.wait_for(lambda: self._closed or not self._taken and self._waiting[0] == ticket)
            if self._closed:
                raise RuntimeError("the service is stopping")
            heapq.heappop(self._waiting)
            self._taken = True
        try:
            yield
        finally:
            with self._changed:
                self._taken = False
                self._changed.notify_all()

    @contextmanager
    def alone(self, wait: float) -> Iterator[bool]:
        """The store to a drop alone; yields whether the sources being read ended within ``wait``
        seconds. None starts meanwhile."""
        deadline = time.monotonic() + wait
        with self._changed:
            free = self._changed.wait_for(lambda: not self._dropping, wait)
            if free:
                self._dropping = True
                free = self._changed.wait_for(lambda: not self._writers, max(0.0, deadline - time.monotonic()))
                if not free:
                    self._end_drop()
        try:
            yield free
        finally:
            if free:
                with self._changed:
                    self._end_drop()

    def _end_drop(self) -> None:
        self._dropping = False
        self._changed.notify_all()

    def close(self) -> None:
        """No batch starts any more: a service that stops leaves the rest to the next read."""
        with self._changed:
            self._closed = True
            self._changed.notify_all()


@dataclass
class Reading:
    """One source being read — for a search, an index or a push —, and how far it is."""
    source: Source
    model: Model                          # the one it is read with
    task: Any = None                      # a push's, which shows the same progress
    done: int = 0                         # chunks written
    total: Optional[int] = None           # none until the source is compared with the store
    began: float = 0.0                    # when its first batch was asked
    report: Optional[Report] = None
    failure: Optional[Exception] = None
    ended: threading.Event = field(default_factory=threading.Event)

    @property
    def key(self) -> Tuple[str, str, str]:
        return (self.source.id, self.source.ref, self.model.collection)

    def progress(self, done: int, total: int) -> None:
        if self.total is None:
            self.began = time.monotonic()
        self.done, self.total = done, total
        if self.task is not None:
            self.task.done, self.task.total = done, total

    @property
    def seconds_left(self) -> Optional[int]:
        """At the pace so far, other sources' batches included; ``None`` while it is not known."""
        if not self.done or self.total is None:
            return None
        return round((time.monotonic() - self.began) / self.done * (self.total - self.done))
