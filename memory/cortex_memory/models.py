"""The models a service holds (ADR-016 §9, 2026-12-29): each loads when a call needs it, in the background,
and leaves memory once unused. One entry by all that loading it takes: two keys of one provider are two
entries, which share a collection."""

from __future__ import annotations

import re
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional

from .embedders import EmbedderError
from .indexer import Indexer, collection_name
from .settings import TESTING_EMBEDDER, ModelSettings

UNUSED = 600.0                            # seconds after which a model, or a store, leaves memory
RETRY = 5.0                               # seconds before a model that failed to load is tried again


def stand_in(model_id: str, testing: bool = False) -> Optional[ModelSettings]:
    """What loads another **local** model again, from its id. ``None`` for an external one: it never stands
    in for another, the search would go to a provider nobody chose."""
    found = re.fullmatch(r"fastembed:(.+)@(\d+)", model_id)
    if found:
        return ModelSettings("local", found[1], int(found[2]))
    found = re.fullmatch(r"test:hashed-trigrams-64-w(\d+)", model_id) if testing else None
    return ModelSettings(TESTING_EMBEDDER, "", int(found[1])) if found else None


class Model:
    """One model. Its ``state``: ``not in memory``, ``loading``, ``ready``, or ``failed``, with why."""

    def __init__(self, wanted: ModelSettings, load: Callable[["Model"], Indexer]):
        self.wanted, self.id = wanted, wanted.id
        self.collection = collection_name(self.id)
        self.failure = ""                               # why it last failed to load; kept while it is tried again
        self.used = time.monotonic()
        self._load = load
        self._changed = threading.Condition()
        self._state = "not in memory"
        self._indexer: Optional[Indexer] = None
        self._users = 0
        self._again = 0.0                               # when one that failed may be tried again

    @property
    def state(self) -> str:
        """One that failed says why until it is tried again, though it left the list of those in memory."""
        return f"failed: {self.failure}" if self.failure and self._state in ("failed", "not in memory") else self._state

    @property
    def out(self) -> bool:
        """Out of memory, and nothing called it since."""
        return self._state == "not in memory"

    @property
    def loaded(self) -> bool:
        return self._state == "ready"

    @property
    def broken(self) -> bool:
        """It failed, and did not load since: no other model answers in its place, which would hide it."""
        return bool(self.failure) and not self.loaded

    def start(self) -> "Model":
        """Load it, unless it is there, or on its way."""
        with self._changed:
            self.used = time.monotonic()
            gone = self.loaded and not getattr(self._indexer.embedder, "alive", True)      # its process ended
            if gone or self._state == "not in memory" or (self._state == "failed" and self.used >= self._again):
                self._state = "loading"
                threading.Thread(target=self._run, name="cortex-memory-load", daemon=True).start()
        return self

    def _run(self) -> None:
        try:
            indexer, state = self._load(self), "ready"
            self.failure = ""
        except Exception as error:                      # the reason goes to who asks, and to status
            indexer, state, self.failure = None, "failed", f"{type(error).__name__}: {error}"
        with self._changed:
            self._indexer, self._state = indexer, state
            self.used = time.monotonic()
            self._again = self.used + RETRY
            self._changed.notify_all()

    def wait(self, seconds: Optional[float] = None) -> bool:
        """Whether it stopped loading, one way or the other."""
        with self._changed:
            return self._changed.wait_for(lambda: self._state != "loading", None if seconds is None else max(0.0, seconds))

    @contextmanager
    def using(self) -> Iterator[Indexer]:
        """Its indexer, which stays as long as it is held."""
        with self._changed:
            if self._state != "ready":
                raise EmbedderError(f"the model {self.id} is {self.state}")
            self._users += 1
            indexer = self._indexer
        try:
            yield indexer
        finally:
            with self._changed:
                self._users -= 1
                self.used = time.monotonic()

    def rest(self, unused: float) -> bool:
        """Leave memory when nothing used it for ``unused`` seconds; whether it is out of it."""
        with self._changed:
            if self._state == "loading" or self._users or time.monotonic() - self.used < unused:
                return False
            indexer, self._indexer, self._state = self._indexer, None, "not in memory"
        if indexer is not None:
            getattr(indexer.embedder, "close", lambda: None)()
        return True

    def resident(self) -> Optional[int]:
        """What its process holds in RAM, in bytes, when it has one. To ask it is not to use it."""
        indexer = self._indexer
        try:
            return indexer.embedder.resident()
        except (EmbedderError, AttributeError):                # it left meanwhile, or runs in this process
            return None
