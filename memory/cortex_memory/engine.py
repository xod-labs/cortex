"""What the service does, apart from HTTP (ADR-016 §3.4, §3.8): it alone opens the store and
loads the model, indexes, searches, and applies pushes.

Two modes. **Local**: the service of one machine; it reads the checkouts it is named, records them
in ``checkouts.json``, and re-reads them before a search. **Server**: a team's; it holds committed
text only, one ref per source at one commit, recorded per collection in ``state.json``, and takes
pushes as tasks under a lock (§3.4, *Pushing to a server*).

A search waits a few seconds at most for the checkouts it re-reads, and a source answers once it was
read whole — locally ``whole.json`` says which, on a server ``state.json`` (§9, 2026-12-29). After a
change of model, a source that the new one does not hold whole yet answers from the last collection of
another local model that does.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from itertools import zip_longest
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from cortex_core.vectors import Filter, Match, VectorStoreError

from . import __version__
from .embedders import EmbedderError, external_id, local_id
from .indexer import Indexer, Listed, MissingText, Plan, Report, collection_name
from .settings import DEFAULT_MODEL, DEFAULT_WINDOW, SPARSE_CHOICES, TESTING_EMBEDDER, Settings
from .sources import Source, SourceError, project_sources, spec_version_of, working_tree
from .turns import FIRST_READ, REREAD, Reading, Turns

API_VERSION = 2                       # 1: 1.11's. A client replaces an older local service
REFRESH_EVERY = 30.0                  # seconds between two re-reads of a local checkout (§3.8)
REFRESH_WAIT = 5.0                    # seconds a search waits for the model, then for the re-reads it needs…
REFRESH_LEAST = 1.0                   # … and for these alone, when the model took them: an edit takes less
MODEL_WAIT = 30.0                     # seconds a request waits for a model that loads
DROP_WAIT = 10.0                      # seconds a drop waits for the sources being read or pushed
MAX_LIMIT = 50
CLASSES = ("cascade", "docs")
KINDS = ("git", "spec", "local")
#: What the search tool says to an agent of an answer that may lack a source.
INDEXING = ("`indexing` lists the sources being read now, and those that wait for a model: one whose `answers` is "
            "false has no hit here yet — say so, and search again later; an empty list means that every source "
            "was read. Each hit names its `model`; scores of two models do not compare, the order does.")


class Refused(Exception):
    """A request the service refuses: 400, with what to do."""
    status = 400


class Conflict(Refused):
    """A push that does not apply as it stands: 409 — read the server's list again."""
    status = 409


class Loading(Refused):
    """The model is not loaded yet: 503 — the same request, later."""
    status = 503


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default


def write_json(path: Path, data, mode: int = 0o644) -> None:
    """Written whole or not at all: a temporary file, then an atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)


def on_disk(folder: Path) -> int:
    """What a folder's files hold, in bytes; a link counts for itself, not for what it names."""
    total = 0
    for at, _, names in os.walk(folder):
        for name in names:
            try:
                total += os.lstat(os.path.join(at, name)).st_size
            except OSError:                       # removed since it was listed
                pass
    return total


def skipping(skipped: Sequence[Sequence[str]]) -> dict:
    """How many layer files a source skipped, and why — each reason once."""
    return {"count": len(skipped), "why": "; ".join(sorted({why for _, why in skipped}))}


# -- the model and the store, from the settings ------------------------------------------------

def models_folder(settings: Settings) -> Path:
    return Path(settings.models) if settings.models else settings.home / "models"


def build_embedder(settings: Settings):
    """The dense embedder and the sparse encoder the settings name. The local model loads for
    seconds: the service does it in the background, and answers ``status`` meanwhile."""
    language = SPARSE_CHOICES[settings.sparse]
    cache = str(models_folder(settings))
    if settings.embedder == TESTING_EMBEDDER:
        from .testing import HashEmbedder, HashSparseEncoder
        delay = float(os.environ.get("CORTEX_MEMORY_TESTING_DELAY", "0") or 0)
        embedder = HashEmbedder(window=settings.embedder_window or 128)
        if delay:
            embedder = _Slow(embedder, delay)
        return embedder, (HashSparseEncoder() if language else None)
    if settings.embedder == "openai-compatible":
        from .embedders import OpenAICompatibleEmbedder
        if not settings.embedder_url or not settings.embedder_model:
            raise Refused("the openai-compatible embedder needs CORTEX_MEMORY_EMBEDDER_URL and "
                          "CORTEX_MEMORY_EMBEDDER_MODEL")
        embedder = OpenAICompatibleEmbedder(settings.embedder_url, settings.embedder_model,
                                            window=settings.embedder_window or DEFAULT_WINDOW,
                                            timeout=settings.embedder_timeout,
                                            query_prefix=settings.embedder_query_prefix,
                                            document_prefix=settings.embedder_document_prefix,
                                            key_env=settings.embedder_key_env or None)
    else:
        from .embedders import FastEmbedDense
        embedder = FastEmbedDense(settings.embedder_model or DEFAULT_MODEL,
                                  window=settings.embedder_window or (None if settings.embedder_model else DEFAULT_WINDOW),
                                  cache_dir=cache)
    sparse = None
    if language:
        from .embedders import FastEmbedSparse
        sparse = FastEmbedSparse("Qdrant/bm25", language=language, cache_dir=cache)
    return embedder, sparse


class LockedStore:
    """A store whose every call holds one lock: an embedded qdrant client is not made for
    threads, and a search may run while a push writes (§3.4)."""

    def __init__(self, store, lock):
        self._store, self._lock = store, lock
        self.capabilities = store.capabilities

    def together(self):
        """Several calls, with none of another thread's between them."""
        return self._lock

    def __getattr__(self, name):
        attr = getattr(self._store, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            with self._lock:
                result = attr(*args, **kwargs)
                return list(result) if name in ("points", "read") else result
        return call


class _Slow:
    """The test embedder, slowed down: a long push, in the component's own tests."""

    def __init__(self, inner, delay: float):
        self._inner, self._delay = inner, delay

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def embed_documents(self, texts):
        time.sleep(self._delay)
        return self._inner.embed_documents(texts)


def model_id(settings: Settings) -> str:
    """The id of the model the settings name, as its embedder will give it: known before it loads."""
    if settings.embedder == "openai-compatible":
        return external_id(settings.embedder_url, settings.embedder_model, settings.embedder_window or DEFAULT_WINDOW,
                           settings.embedder_document_prefix)
    if settings.embedder == TESTING_EMBEDDER:
        return f"test:hashed-trigrams-64-w{settings.embedder_window or 128}"
    return local_id(settings.embedder_model or DEFAULT_MODEL, settings.embedder_window)


def settings_of(settings: Settings, model: str) -> Optional[Settings]:
    """The settings that load another **local** model again, from its id. ``None`` for an external one:
    it never stands in for another, the search would go to a provider nobody chose (§9)."""
    found = re.fullmatch(r"fastembed:(.+)@(\d+)", model)
    if found:
        return replace(settings, embedder="local", embedder_model=found[1], embedder_window=int(found[2]))
    found = re.fullmatch(r"test:hashed-trigrams-64-w(\d+)", model) if settings.testing else None
    return replace(settings, embedder=TESTING_EMBEDDER, embedder_window=int(found[1])) if found else None


class Model:
    """A model the service loads, or holds: once ``ready``, its indexer, or why it ``failed``."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.id = model_id(settings)
        self.ready = threading.Event()
        self.failure = ""
        self.indexer: Optional[Indexer] = None

    @property
    def collection(self) -> str:
        return collection_name(self.id)

    @property
    def loaded(self) -> bool:
        return self.ready.is_set() and self.indexer is not None

    @property
    def state(self) -> str:
        return "ready" if self.loaded else f"failed: {self.failure}" if self.failure else "loading"


def build_store(settings: Settings):
    from .qdrant_store import QdrantVectorStore
    if settings.qdrant_url:
        key = os.environ.get(settings.qdrant_key_env, "") if settings.qdrant_key_env else ""
        if settings.qdrant_key_env and not key:
            raise Refused(f"the qdrant server's key is read from ${settings.qdrant_key_env}, which is not set")
        return QdrantVectorStore(url=settings.qdrant_url, api_key=key or None)
    folder = settings.home / "index" / "qdrant"           # index/ is the stores' alone (§3.3)
    folder.mkdir(parents=True, exist_ok=True)
    return QdrantVectorStore(path=str(folder))


# -- sources on the wire -----------------------------------------------------------------------

def wire_docs(docs: Any) -> None:
    if docs is not None and not (isinstance(docs, list) and all(isinstance(d, str) for d in docs)):
        raise Refused("`docs` is a list of folders")


def wire_source(raw: Mapping[str, Any]) -> Tuple[Source, str, str]:
    """A source as a request names it, with its role and its alias in the caller's project."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("id"), str) or not raw["id"]:
        raise Refused("each source is an object with its `id`")
    wire_docs(raw.get("docs"))
    kind = raw.get("kind", "git")
    if kind not in KINDS:
        raise Refused(f"a source's kind is git, spec or local, not {kind!r}")
    return (Source(raw["id"], kind, str(raw.get("root", "")), str(raw.get("ref", "")),
                   str(raw.get("spec_version", ""))),
            str(raw.get("role", "")), str(raw.get("alias", "")))


@dataclass
class Task:
    id: str
    kind: str
    source: str = ""
    state: str = "running"            # running, done, failed
    done: int = 0
    total: int = 0
    error: str = ""
    reports: List[dict] = field(default_factory=list)
    started: float = field(default_factory=time.time)

    def view(self) -> dict:
        data = asdict(self)
        data.pop("started")
        return data


class Engine:
    def __init__(self, settings: Settings, *, server: bool):
        self.settings = settings
        self.server = server
        self.instance = uuid.uuid4().hex
        self.started = now()
        self.lock = threading.RLock()           # the state files, the locks of pushes
        self.turns = Turns()                    # who writes the store, batch by batch, and when a drop may
        self.store_lock = threading.RLock()     # every call to the store
        self.tasks: Dict[str, Task] = {}
        self.busy: Dict[Tuple[str, str], str] = {}          # (source, collection) → task id
        self.refreshed: Dict[Tuple[str, str], float] = {}   # when each checkout was last read
        self.reads = threading.Condition()                  # of the two below
        self.readings: Dict[Tuple[str, str], Reading] = {}  # the sources being read: one task at a time each
        self.failed: Dict[Tuple[str, str], str] = {}        # why the last read of a source failed
        self.store = None
        self.wanted = Model(settings)
        self.others: Dict[str, Model] = {}      # by collection, those a source still answers from
        self.ids: Dict[str, str] = {}           # each collection's model, as the store records it

    # -- life ----------------------------------------------------------------------------------

    def open(self) -> None:
        self.store = LockedStore(build_store(self.settings), self.store_lock)

    def load(self) -> None:
        """Load the model, in the background: ``status`` answers meanwhile (§3.8)."""
        self._load(self.wanted)

    def _load(self, model: Model) -> None:
        def run():
            try:
                embedder, sparse = build_embedder(model.settings)
                indexer = Indexer(self.store, embedder, sparse)
                if model is self.wanted:                       # another's collection is there, and stays as it is
                    indexer.ensure()
                    if not self.server:
                        filled = {info.name for info in self.store.collections() if info.points}
                        for name in set(self.holdings()) - filled:
                            self._forget(collection=name)      # its folder was removed by hand
                model.id = embedder.model_id
                model.indexer = indexer
            except Exception as error:                     # the reason goes to status
                model.failure = f"{type(error).__name__}: {error}"
            finally:
                model.ready.set()
        threading.Thread(target=run, name="cortex-memory-load", daemon=True).start()

    def close(self) -> None:
        self.turns.close()
        if self.store is not None:
            try:
                self.store.close()
            except Exception:
                pass

    @property
    def working(self) -> bool:
        """Whether a task or a source's read runs: the service does not stop meanwhile."""
        return bool(self.readings) or any(t.state == "running" for t in list(self.tasks.values()))

    def require(self, *, background: bool = False) -> Indexer:
        """The indexer, once the model is loaded: a request waits for it a while, what runs in the
        ``background`` as long as a first download takes."""
        model = self.wanted
        if not model.ready.wait(None if background else MODEL_WAIT):
            raise Loading(f"the model {model.id} is still loading: the first time, it is downloaded, which takes "
                          "minutes — ask again once `cortex-memory status` says it is ready")
        if model.indexer is None:
            again = "" if self.server else "; once that is put right, `cortex-memory stop`, and the next command loads it"
            raise EmbedderError(f"the model failed to load — {model.failure}{again}")
        return model.indexer

    @property
    def collection(self) -> str:
        return self.wanted.collection

    def _model_id(self, collection: str) -> str:
        """The model of a collection; nothing for one the store does not hold."""
        if collection == self.collection:
            return self.wanted.id
        if collection not in self.ids:
            self.ids.update({info.name: info.model_id for info in self.store.collections()})
        return self.ids.get(collection, "")

    def _model(self, collection: str) -> Model:
        """The model of a collection that ``_place`` gave, which starts to load when it was not."""
        if collection == self.collection:
            return self.wanted
        with self.lock:
            if collection not in self.others:
                self.others[collection] = Model(settings_of(self.settings, self._model_id(collection)))
                self._load(self.others[collection])
            return self.others[collection]

    # -- state ---------------------------------------------------------------------------------

    @property
    def state_file(self) -> Path:
        return self.settings.home / ("state.json" if self.server else "checkouts.json")

    def state(self) -> dict:
        with self.lock:                                 # Windows replaces no file that another thread reads
            return read_json(self.state_file, {})

    def held(self, source_id: str) -> Optional[dict]:
        """On a server, what it records of a source in the current collection."""
        return self.state().get(self.collection, {}).get(source_id)

    def _record(self, source: Source, commit: str, skipped: dict) -> None:
        with self.lock:
            data = self.state()
            data.setdefault(self.collection, {})[source.id] = {
                "ref": source.ref, "commit": commit, "kind": source.kind,
                "spec_version": source.spec_version, "indexed_at": now(), "skipped": skipped}
            write_json(self.state_file, data)

    # -- the sources read whole ----------------------------------------------------------------

    @property
    def whole_file(self) -> Path:
        return self.settings.home / "whole.json"

    def whole(self) -> set:
        """The sources the current collection holds whole, by id and ref."""
        return {(key[0], row["ref"]) for key, row in self.holdings().get(self.collection, {}).items()}

    def _key(self, source: Source) -> Tuple[str, str]:
        """What names a source in a request: a client knows no server's ref, which holds one a source."""
        return source.id, "" if self.server else source.ref

    def holdings(self) -> Dict[str, Dict[Tuple[str, str], dict]]:
        """By collection, the sources it holds whole: each one's row, its ref and since when, by ``_key``."""
        if self.server:
            return {name: {(sid, ""): {**row, "at": row["indexed_at"]} for sid, row in rows.items()}
                    for name, rows in self.state().items()}
        with self.lock:
            data = read_json(self.whole_file, {})
        return {name: {(row["id"], row["ref"]): {**row, "at": row["read_at"]} for row in rows}
                for name, rows in data.items()}

    def _place(self, source: Source, holdings: Mapping[str, Mapping]) -> Tuple[Optional[Source], str]:
        """Where a source answers from: the wanted model's collection when the source is whole there, else,
        of the other local models', the one that was read whole last; "" when there is none (§9). With it,
        the source as it is held: on a server, its ref is the record's, and ``None`` was never pushed."""
        found = {name: rows[self._key(source)] for name, rows in holdings.items() if self._key(source) in rows}
        usable = [name for name in found if settings_of(self.settings, self._model_id(name))]
        latest = max(usable or found, key=lambda name: (found[name]["at"], name), default="")
        name = self.collection if self.collection in found else latest
        if self.server:
            row = found.get(name)
            source = row and Source(source.id, row["kind"], "", row["ref"], row.get("spec_version", ""))
        return source, name if name == self.collection or usable else ""

    def _forget(self, gone=lambda key: True, *, collection: str = "") -> None:
        """Local sources that are whole no longer, in every collection or in one."""
        with self.lock:
            data = read_json(self.whole_file, {})
            for name in [collection] if collection else list(data):
                data[name] = [row for row in data.get(name, []) if not gone((row["id"], row["ref"]))]
            write_json(self.whole_file, {name: rows for name, rows in data.items() if rows})

    def _record_whole(self, source: Source) -> None:
        with self.lock:
            data = read_json(self.whole_file, {})
            rows = data.setdefault(self.collection, [])
            rows[:] = [row for row in rows if (row["id"], row["ref"]) != (source.id, source.ref)]
            rows.append({"id": source.id, "ref": source.ref, "read_at": now()})
            write_json(self.whole_file, data)

    # -- tasks ---------------------------------------------------------------------------------

    def _start(self, task: Task, work) -> Task:
        self.tasks[task.id] = task

        def run():
            try:
                work(task)
                task.state = "done"
            except Exception as error:
                task.state = "failed"
                task.error = f"{type(error).__name__}: {error}"
                if os.environ.get("CORTEX_MEMORY_TRACE"):
                    traceback.print_exc()
        threading.Thread(target=run, name=f"cortex-memory-{task.kind}", daemon=True).start()
        return task

    def task(self, task_id: str) -> Task:
        found = self.tasks.get(task_id)
        if found is None:
            raise Refused(f"no task {task_id}: the service restarted since, or the id is wrong")
        return found

    # -- searching -----------------------------------------------------------------------------

    def _reread(self, source: Source, role: str, alias: str, docs: Optional[Sequence[str]]) -> Optional[Reading]:
        """Locally, the read of a checkout that a search needs first: the one that runs, or a new one, at
        most once every 30 seconds (§3.8). The docs roots its last ``index`` was given hold until the
        next; ``docs`` are those of a first read."""
        if self.server or not source.root or not Path(source.root).is_dir():
            return None
        reading = Reading(source)
        with self.reads:
            running = self.readings.get(reading.key)
            if running or time.time() - self.refreshed.get(reading.key, 0.0) < REFRESH_EVERY:
                return running
            self.readings[reading.key] = reading

        def work(reading: Reading) -> None:
            recorded = self._recorded(source)
            roots = recorded.get("docs") if recorded else docs
            self._read(reading, None if recorded else source.root, role, alias, roots)
        self._in_background(lambda: self._run(reading, work))
        return reading

    @staticmethod
    def _in_background(work) -> None:
        threading.Thread(target=work, name="cortex-memory-read", daemon=True).start()

    def _run(self, reading: Reading, work) -> None:
        """Do ``work``, the read of a source, already in ``readings``; its failure is kept, never raised."""
        try:
            self.require(background=True)                      # before its turn: a drop does not wait for a download
            with self.turns.writing():
                work(reading)
            self.failed.pop(reading.key, None)
        except Exception as error:
            reading.failure = error
            self.failed[reading.key] = str(error) or type(error).__name__
            if os.environ.get("CORTEX_MEMORY_TRACE"):
                traceback.print_exc()
        finally:
            with self.reads:
                del self.readings[reading.key]
                self.reads.notify_all()
            reading.ended.set()

    def _enter(self, reading: Reading) -> None:
        """Take the place of a source's one read, once the one that runs ended."""
        with self.reads:
            self.reads.wait_for(lambda: reading.key not in self.readings)
            self.readings[reading.key] = reading

    def _read(self, reading: Reading, project: Optional[str], role: str, alias: str,
              docs: Optional[Sequence[str]], *, rebuild: bool = False) -> None:
        """Bring the store to a checkout as it is now, then record it, whole."""
        source, indexer, began = reading.source, self.require(background=True), time.time()
        first = rebuild or reading.key not in self.whole()
        try:
            plan = indexer.plan(source, working_tree(source), docs=docs, rebuild=rebuild)
        except SourceError as error:                           # of the project's sources, which one
            raise SourceError(f"{source.id}: {error}") from None
        if rebuild:
            self._forget(lambda key: key == reading.key, collection=self.collection)
        reading.report = self._write(reading, plan, first)
        self._remember(project, source, role, alias, docs, reading.report)
        self._record_whole(source)
        self.refreshed[reading.key] = began                    # an edit made since is read by the next

    def _write(self, reading: Reading, plan: Plan, first: bool) -> Report:
        rank = FIRST_READ if first else REREAD
        return self.require().write(plan, turn=lambda left: self.turns.batch((rank, left)), progress=reading.progress)

    def _indexing(self, sources: Sequence[Tuple[Source, str, str]]) -> Tuple[Dict[Tuple[str, str], dict], dict]:
        """The sources being read among ``sources`` — every one when none is named —, and how far each is;
        then what the collections hold, looked at second: a source read whole meanwhile is there."""
        named = {self._key(source): (role, alias) for source, role, alias in sources}
        with self.reads:
            readings = list(self.readings.values())
        holdings, rows = self.holdings(), {}
        for reading in sorted(readings, key=lambda r: r.key):
            key = self._key(reading.source)
            if named and key not in named:
                continue
            role, alias = named.get(key, ("", ""))
            rows[key] = {"id": reading.source.id, "ref": reading.source.ref, "role": role, "alias": alias,
                         "answers": bool(self._place(reading.source, holdings)[1]), "done": reading.done,
                         "total": reading.total, "seconds_left": reading.seconds_left,
                         "error": self.failed.get(reading.key, "")}
        return rows, holdings

    def _recorded(self, source: Source) -> Optional[dict]:
        """What ``checkouts.json`` holds of a checkout: the same in every project that names it."""
        rows = [row for entry in self.state().values() for row in entry["sources"]
                if (row["id"], row["ref"]) == (source.id, source.ref)]
        return rows[0] if rows else None

    def _remember(self, project: Optional[str], source: Source, role: str, alias: str,
                  docs: Optional[Sequence[str]], report: Report) -> None:
        """Record a checkout just read, in ``project`` and in each other that names it. One that a
        search read first is in none: its own folder stands for its project."""
        facts = {"docs": None if docs is None else list(docs), "indexed_at": now(),
                 "skipped": skipping(report.skipped)}
        with self.lock:
            data = self.state()
            key = (source.id, source.ref)
            if project is not None:
                entry = data.setdefault(project, {"sources": []})
                if key not in [(row["id"], row["ref"]) for row in entry["sources"]]:
                    entry["sources"].append({"id": source.id, "ref": source.ref})
            for name, other in data.items():
                for row in other["sources"]:
                    if (row["id"], row["ref"]) == key:
                        row.update(facts, kind=source.kind, root=source.root, spec_version=source.spec_version)
                        if name == project:
                            row.update(role=role, alias=alias)
            write_json(self.state_file, data)

    def search(self, query: str, sources: Sequence[Mapping[str, Any]], *, limit: int = 8,
               classes: Sequence[str] = ()) -> dict:
        """``hits``, of the sources read whole, and ``indexing``: those being read, whether each answers
        meanwhile, and how far it is. Empty when everything was read."""
        if not isinstance(query, str) or not query.strip():
            raise Refused("a search needs a query")
        if not isinstance(limit, int) or not 0 < limit <= MAX_LIMIT:
            raise Refused(f"`limit` is between 1 and {MAX_LIMIT}, not {limit!r}")
        unknown = [c for c in classes if c not in CLASSES]
        if unknown:
            raise Refused(f"`class` is cascade, docs or both, not {unknown[0]!r}")
        if not sources:
            raise Refused("a search names the sources to search in")
        began = time.monotonic()
        wired = [wire_source(raw) for raw in sources]
        others = self._others(wired)
        for model in others:                                     # started with the wanted one: both load at once
            model.ready.wait(max(0.0, began + MODEL_WAIT - time.monotonic()))
        if not others or self.wanted.ready.wait(max(0.0, began + REFRESH_WAIT - time.monotonic())):
            self.require()                                       # else what the others hold answers meanwhile
        deadline = max(began + REFRESH_WAIT, time.monotonic() + REFRESH_LEAST)
        reads = [self._reread(*row, raw.get("docs")) for row, raw in zip(wired, sources)]
        for reading in filter(None, reads):
            if reading.ended.wait(max(0.0, deadline - time.monotonic())) and reading.failure:
                raise reading.failure
        indexing, holdings = self._indexing(wired)
        asked: Dict[str, Dict[Tuple[str, str], Tuple[Source, str, str]]] = {}      # each source, of one collection
        for given, role, alias in wired:
            source, collection = self._place(given, holdings)
            if source is None or not (collection or self.server):
                continue                                         # never pushed, or being read: nothing to search
            model = self._model(collection) if collection else None
            if model and model.loaded:
                asked.setdefault(collection, {})[source.id, source.ref] = (source, role, alias)
                continue
            why = (f"its model {model.id} is " + ("loading" if not model.failure else model.state) if model else
                   "it was not pushed again since the change of model")
            row = indexing.setdefault(self._key(given), {
                "id": source.id, "ref": source.ref, "role": role, "alias": alias, "done": None, "total": None,
                "seconds_left": None, "error": ""})
            row.update(answers=False, error=row["error"] or why)
        lists = [self._hits(self._model(name), query, asked[name], limit, tuple(classes))
                 for name in sorted(asked, key=lambda name: (name != self.collection, name))]
        # Cosines of two models do not compare: their lists merge by rank, the wanted model's first (§9).
        hits = [hit for rank in zip_longest(*lists) for hit in rank if hit]
        return {"hits": hits[:limit], "indexing": list(indexing.values())}

    def _others(self, sources: Sequence[Tuple[Source, str, str]]) -> List[Model]:
        """The models, other than the wanted one, that some of the sources answer from now: they load."""
        holdings = self.holdings()
        names = {self._place(source, holdings)[1] for source, _, _ in sources} - {"", self.collection}
        return [self._model(name) for name in names]

    @staticmethod
    def _hits(model: Model, query: str, asked: Mapping[Tuple[str, str], Tuple[Source, str, str]], limit: int,
              classes: Sequence[str]) -> List[dict]:
        found = []
        for hit in model.indexer.search(query, [source for source, _, _ in asked.values()], limit=limit, classes=classes):
            p = hit.payload
            if (p["source"], p["ref"]) not in asked:
                continue                  # a source and a ref of two different checkouts (§3.8)
            _, role, alias = asked[p["source"], p["ref"]]
            found.append({
                "text": p["text"], "source": p["source"], "role": role, "alias": alias, "path": p["path"],
                "heading": list(p["heading"]), "class": p["class"], "spec_version": p.get("spec_version", ""),
                "score": hit.score, "dense_score": hit.dense_score, "sparse_rank": hit.sparse_rank,
                "sparse_score": hit.sparse_score, "model": model.id,
            })
        return found

    # -- status --------------------------------------------------------------------------------

    def brief(self) -> dict:
        """What joining the service asks: no call to the store, which an index holds for long."""
        return {
            "version": __version__, "api": API_VERSION, "instance": self.instance,
            "mode": "server" if self.server else "local", "model": self.wanted.id, "model_state": self.wanted.state,
            "sparse": self.settings.sparse,
            "tasks": [t.view() for t in list(self.tasks.values()) if t.state == "running"],
        }

    def status(self, sources: Sequence[Mapping[str, Any]] = ()) -> dict:
        """Answers before the model is loaded."""
        from .qdrant_store import LOCAL_POINTS_MARK
        loaded, wired = self.wanted.loaded, [wire_source(raw) for raw in sources]
        indexing, holdings = self._indexing(wired)
        data: Dict[str, Any] = {**self.brief(), "collections": [], "sources": [], "warnings": [],
                                "indexing": list(indexing.values())}
        home = self.settings.home
        data["disk"] = {"index": None if self.settings.qdrant_url else on_disk(home / "index"),
                        "models": on_disk(models_folder(self.settings))}
        if not self.server:
            data["service"] = {"pid": os.getpid(), "started": self.started, "home": str(home)}
        if self.store is None:
            return data
        known = self._all_sources()
        answering = [self._place(source, holdings)[1] for source, _, _ in known]
        for info in self.store.collections():
            data["collections"].append({"name": info.name, "model": info.model_id, "points": info.points,
                                        "current": loaded and info.name == self.collection})
            if not self.server and info.points >= 0.9 * LOCAL_POINTS_MARK:
                data["warnings"].append(f"{info.name} holds {info.points} points: embedded mode searches by "
                                        f"brute force, and qdrant warns past {LOCAL_POINTS_MARK} — a server "
                                        "is the answer (CORTEX_MEMORY_URL)")
            if loaded and info.name != self.collection:
                left = answering.count(info.name)
                data["warnings"].append(f"{info.name} is another model's: " + (
                    f"{left} source{'s' * (left > 1)} still answer{'s' * (left < 2)} from it, not "
                    f"{'pushed' if self.server else 'read'} again since the change of model" if left
                    else "drop it on the qdrant server once no machine uses it" if self.settings.qdrant_url
                    else "nothing reads it any more" if self.server
                    else "`cortex-memory index --drop-stale` drops it"))
        data["warnings"] += [f"{model.id} did not load, and the sources that only it holds do not answer — "
                             f"{model.failure}" for model in list(self.others.values()) if model.failure]
        if not loaded:
            return data
        for given, role, alias in wired or known:
            source, collection = self._place(given, holdings)
            if source is None:
                continue                                         # never pushed
            row = {"id": source.id, "ref": source.ref, "role": role, "alias": alias,
                   "model": self._model_id(collection) if collection else ""}         # the one that answers
            for cls in CLASSES:
                row[cls] = self.store.count(collection or self.collection, Filter((
                    Match("source", source.id), Match("ref", source.ref), Match("class", cls))))
            records = [rows[self._key(source)] for name, rows in holdings.items()
                       if self._key(source) in rows and collection in ("", name)]          # with no answer, the last push
            found = max(records, key=lambda row: row["at"], default=None) if self.server else self._recorded(source)
            if found:                                          # else: named here, and never read yet
                row.update({k: found[k] for k in ("commit", "indexed_at", "skipped") if k in found})
            data["sources"].append(row)
        return data

    def _all_sources(self) -> List[Tuple[Source, str, str]]:
        if self.server:
            return [(Source(i, "git", "", ""), "", "") for i in sorted({i for rows in self.state().values() for i in rows})]
        seen = {}
        for project in self.state().values():
            for raw in project["sources"]:
                source, role, alias = wire_source(raw)
                seen.setdefault((source.id, source.ref), (source, role, alias))
        return list(seen.values())

    # -- local indexing ------------------------------------------------------------------------

    def index_local(self, project: str, sources: Sequence[Mapping[str, Any]], *,
                    docs: Optional[Sequence[str]] = None, rebuild: bool = False) -> Task:
        if self.server:
            raise Refused("a server takes pushes of commits, not checkouts: `cortex-memory index` with "
                          "CORTEX_MEMORY_URL pushes")
        wire_docs(docs)
        resolved = [wire_source(raw) for raw in sources]
        for source, _, _ in resolved:
            if not source.root or not Path(source.root).is_dir():
                raise Refused(f"{source.id}: its checkout {source.root!r} is not a folder of this machine")
        task = Task(uuid.uuid4().hex, "index", total=len(resolved))

        def read(source: Source, role: str, alias: str) -> Reading:
            reading = Reading(source)

            def work(reading: Reading) -> None:
                self._read(reading, project, role, alias, docs, rebuild=rebuild)

            def run() -> None:
                self._enter(reading)
                self._run(reading, work)
            self._in_background(run)
            return reading

        def work(task: Task) -> None:
            self.require(background=True)
            unread, failures = [], []
            readings = [(read(*row), row) for row in resolved]                  # side by side: `Turns` orders them
            for reading, (source, role, alias) in readings:
                reading.ended.wait()
                if reading.failure:                            # the others are read all the same
                    (unread if isinstance(reading.failure, SourceError) else failures).append(reading.failure)
                    continue
                row = asdict(reading.report)
                row.update(role=role, alias=alias, ref=source.ref)
                task.reports.append(row)
                task.done += 1
            if failures:
                raise failures[0]
            named = {(source.id, source.ref) for source, _, _ in resolved}
            with self.lock:                                    # the sources the project no longer names
                data = self.state()
                entry = data.setdefault(project, {"sources": []})
                entry["sources"] = [row for row in entry["sources"] if (row["id"], row["ref"]) in named]
                write_json(self.state_file, data)
            if unread:
                raise SourceError("; ".join(map(str, unread)))
        return self._start(task, work)

    @contextmanager
    def _alone(self, source_id: str = "") -> Iterator[None]:
        """The store to a drop alone, and the state files. An index or a push may last longer than the
        caller waits for its answer: a conflict, at once when it is a push of the same source."""
        def pushed() -> None:
            if any(k[0] == source_id for k in self.busy):
                raise Conflict(f"{source_id}: a push of it is running; try again once it ended")
        with self.lock:
            pushed()
        with self.turns.alone(DROP_WAIT) as free:
            if not free:
                raise Conflict("an index or a push is running: nothing was dropped; try again once it ended")
            with self.lock:
                pushed()
                yield

    @staticmethod
    def _read_now(data: Mapping[str, Any]) -> set:
        """The sources that the projects recorded here read today: one moved to another spec since its last
        ``index``, and a search read the new one. That one is recorded under its own folder, no project's."""
        read = set()
        for project, entry in data.items():
            if spec_version_of(Path(project)) is None:
                try:
                    read |= {item.source.id for item in project_sources(Path(project))}
                except (SourceError, OSError):                                 # not known: what it read then
                    read |= {row["id"] for row in entry["sources"]}
        return read

    def drop_stale(self) -> dict:
        """Locally: the points of checkouts whose folder is gone, the spec sources no checkout
        indexed here still reads, and the collections of other models. On a qdrant server, which
        other machines may share, the first alone: the rest may be theirs."""
        if self.server:
            raise Refused("on a server, `--drop-source` removes a source; `--drop-stale` is local")
        indexer = self.require()
        dropped = {"checkouts": [], "sources": [], "collections": []}
        shared = bool(self.settings.qdrant_url)
        with self._alone():
            data = self.state()
            read = self._read_now(data)
            live: Dict[Tuple[str, str], bool] = {}
            for project, entry in list(data.items()):
                gone, kept = not Path(project).is_dir(), []
                for raw in entry["sources"]:
                    source, _, _ = wire_source(raw)
                    alive = not gone and (Path(source.root).is_dir() if source.ref else source.id in read)
                    live[(source.id, source.ref)] = live.get((source.id, source.ref), False) or alive
                    kept += [raw] if alive else []
                entry["sources"] = kept
                if gone:
                    dropped["checkouts"].append(project)
                if not kept:
                    del data[project]
            for (sid, ref), alive in sorted(live.items()):
                if not alive and (ref or not shared):
                    self.store.delete(indexer.collection, where=Filter((Match("source", sid), Match("ref", ref))))
                    dropped["sources"].append(f"{sid} ({ref or 'spec'})")
            # points of a source no recorded checkout names — a spec version no project reads any more
            for pid, payload in [] if shared else list(self.store.points(indexer.collection)):
                key = (payload["source"], payload["ref"])
                if key not in live:
                    self.store.delete(indexer.collection, where=Filter((Match("source", key[0]), Match("ref", key[1]))))
                    dropped["sources"].append(f"{key[0]} ({key[1] or 'spec'})")
                    live[key] = False
            for info in self.store.collections():
                if info.name != indexer.collection and not shared:
                    self.store.drop_collection(info.name)
                    self._forget(collection=info.name)
                    self.others.pop(info.name, None)
                    dropped["collections"].append(info.name)
            write_json(self.state_file, data)
            self._forget(lambda key: not live.get(key, False))
            self.refreshed = {}                                # what was dropped is read again when searched
        return dropped

    # -- a server's pushes ---------------------------------------------------------------------

    def sections(self, source_id: str) -> dict:
        """A source's sections in the current collection — keys, classes and hashes — and what is recorded."""
        indexer = self.require()
        found = self.held(source_id) if self.server else None
        if found is None:
            return {"held": False, "ref": None, "commit": None, "sections": []}
        source = Source(source_id, found["kind"], "", found["ref"], found.get("spec_version", ""))
        existing = indexer.held(source)
        return {"held": True, "ref": found["ref"], "commit": found["commit"],
                "sections": [{"path": k[0], "heading": list(k[1]), "occurrence": k[2], "hash": v[0], "cls": v[2]}
                             for k, v in sorted(existing.items())]}

    def push(self, body: Mapping[str, Any]) -> Task:
        """Check a push, take its lock, and apply it as a task (§3.4, *Pushing to a server*)."""
        if not self.server:
            raise Refused("a push goes to a server: the local service reads checkouts itself")
        indexer = self.require()
        source, _, _ = wire_source(body.get("source") or {})
        if source.kind == "local":
            raise Refused(f"{source.id} is a local source: it is never pushed")
        if source.kind == "git" and not source.ref:
            raise Refused(f"{source.id}: a push names the ref it holds")
        if source.kind == "spec" and source.ref:
            raise Refused(f"{source.id}: a spec source's ref is empty")
        commit = body.get("commit") or ""
        expected = body.get("expected") or None
        if source.kind == "git" and not commit:
            raise Refused(f"{source.id}: a push names its commit")
        try:
            listed = [Listed(str(s["path"]), tuple(s["heading"]), int(s["occurrence"]), str(s["cls"]),
                             str(s["hash"]), s.get("text")) for s in body.get("sections", [])]
        except (KeyError, TypeError, ValueError):
            raise Refused("each section is {path, heading, occurrence, cls, hash, text?}") from None
        try:
            skipped = skipping([(str(path), str(why)) for path, why in body.get("skipped") or []])
        except (TypeError, ValueError):
            raise Refused("`skipped` lists the layer files left out, each with why") from None
        for item in listed:
            if item.cls not in CLASSES:
                raise Refused(f"{item.path}: class {item.cls!r} is cascade or docs")
        key = (source.id, indexer.collection)
        with self.lock:
            if key in self.busy:
                raise Conflict(f"{source.id}: a push of it is running (task {self.busy[key]}); try again once it ended")
            found = self.held(source.id)
            if found is not None and found["ref"] != source.ref:
                raise Conflict(f"{source.id}: the server holds its ref {found['ref']!r}, not {source.ref!r} — "
                               "set CORTEX_MEMORY_REF, or `--drop-source` it first")
            if source.kind == "spec" and found is not None:
                raise Conflict(f"{source.id}: the server holds it already — a spec's text is the same everywhere")
            recorded = found["commit"] if found else None
            if (recorded or None) != expected:
                raise Conflict(f"{source.id}: the server is at {recorded or 'nothing'}, not "
                               f"{expected or 'nothing'} — read its list again")
            existing = indexer.held(source)
            for item in listed:
                held = existing.get(item.key)
                if item.text is None and (held is None or (held[0], held[2]) != (item.hash, item.cls)):
                    raise Conflict(f"{item.path}: the server lacks the {item.cls} section of hash {item.hash[:12]}, and its "
                                   "text was not sent — read its list again")
            task = Task(uuid.uuid4().hex, "push", source=source.id)
            self.busy[key] = task.id

        def write(reading: Reading) -> None:
            reading.report = self._write(reading, indexer.plan_listed(source, listed), found is None)
            self._record(source, commit, skipped)            # once every section is written, and only then

        def work(task: Task) -> None:
            reading = Reading(source, task=task)
            try:
                self._enter(reading)
                self._run(reading, write)
                if reading.failure:
                    raise reading.failure
                task.reports.append(asdict(reading.report))
            finally:
                with self.lock:
                    self.busy.pop(key, None)
        return self._start(task, work)

    def drop_source(self, source_id: str) -> dict:
        """Every point of a source, in every collection, and what is recorded of it."""
        if not source_id:
            raise Refused("`--drop-source` names a source")
        with self._alone(source_id):
            dropped = 0
            for info in self.store.collections():
                where = Filter((Match("source", source_id),))
                dropped += self.store.delete(info.name, where=where)
            data = self.state()
            if self.server:
                for entries in data.values():
                    entries.pop(source_id, None)
            else:
                for entry in data.values():
                    entry["sources"] = [s for s in entry["sources"] if s["id"] != source_id]
            write_json(self.state_file, data)
            if not self.server:
                self._forget(lambda key: key[0] == source_id)
            self.refreshed = {k: v for k, v in self.refreshed.items() if k[0] != source_id}
        return {"source": source_id, "points": dropped}


def report_lines(row: Mapping[str, Any]) -> List[str]:
    """A report, as `index` prints it."""
    lines = [f"{row['source']}: {row['added']} added, {row['updated']} changed, {row['deleted']} removed, "
             f"{row['unchanged']} unchanged — {row['chunks']} chunks embedded"]
    skipped = row.get("skipped") or []
    if skipped:
        lines.append(f"  {len(skipped)} layer files skipped:")
        lines.extend(f"    {path}: {why}" for path, why in skipped)
    return lines


__all__ = ["Engine", "Refused", "Conflict", "API_VERSION", "report_lines", "SourceError", "VectorStoreError",
           "MissingText", "Report", "collection_name"]
