"""What the service does, apart from HTTP (ADR-016 §3.4, §3.8): it alone opens the stores and
loads the models, indexes, searches, and applies pushes.

Two modes. **Local**: the service of one machine; it reads the checkouts it is named, records them
in ``checkouts.json``, and re-reads them before a search. **Server**: a team's; it holds committed
text only, one ref per source at one commit, recorded per collection in ``state.json``, and takes
pushes as tasks under a lock (§3.4, *Pushing to a server*).

A search waits a few seconds at most for the checkouts it re-reads, and a source answers once it was
read whole — locally ``whole.json`` says which, on a server ``state.json`` (§9, 2026-12-29). After a
change of model, a source that the new one does not hold whole yet answers from the last collection of
another local model that does.

Several models serve side by side. Locally a call names its own; on a server, a file gives a source its
model. Each loads when it is needed, and leaves memory once unused, with its store (§9, 2026-12-29).
"""

from __future__ import annotations

import gc
import json
import os
import threading
import time
import traceback
import uuid
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from itertools import zip_longest
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from cortex_core.vectors import Filter, Match, VectorStoreError

from . import __version__, models
from .embedders import EmbedderError
from .folders import OLD, Folders, Records
from .indexer import Indexer, Listed, MissingText, Report, collection_name
from .models import Model, stand_in
from .settings import ModelSettings, Settings, SettingsError, model_of, model_settings, source_models
from .sources import Source, SourceError, project_sources, spec_version_of, working_tree
from .turns import FIRST_READ, REREAD, Reading, Turns

API_VERSION = 2                       # 1: 1.11's. A client replaces an older local service
REFRESH_EVERY = 30.0                  # seconds between two re-reads of a local checkout (§3.8)
REFRESH_WAIT = 5.0                    # seconds a search waits for the model, then for the re-reads it needs…
REFRESH_LEAST = 1.0                   # … and for these alone, when the model took them: an edit takes less
MODEL_WAIT = 30.0                     # seconds a request waits for a model that loads
REST_EVERY = 15.0                     # seconds between two looks for a model or a store that nothing uses
DROP_WAIT = 10.0                      # seconds a drop waits for the sources being read or pushed
MAX_LIMIT = 50
CLASSES = ("cascade", "docs")
KINDS = ("git", "spec", "local")
#: What the search tool says to an agent of an answer that may lack a source.
INDEXING = ("`indexing` lists the sources being read now, and those that wait for a model: one whose `answers` is "
            "false has no hit here yet — say so, and search again later; an empty list means that every source "
            "was read. Each hit names its `model`; scores of two models do not compare, the order does.")


#: What is said while the index of 1.11 is copied: about a minute for 9,000 points.
COPYING = "the index of an earlier version is being copied, each model in a folder of its own: nothing is embedded again"

#: Why a source that a server recorded has no text (§9, *after the first review of 1.12.0*).
LOST = "hybrid search was turned on or off while 1.11 ran again, and its text was not kept: push it again"


class Refused(Exception):
    """A request the service refuses: 400, with what to do."""
    status = 400


class Conflict(Refused):
    """A push that does not apply as it stands: 409 — read the server's list again."""
    status = 409


class Loading(Refused):
    """The model is not loaded yet: 503 — the same request, later."""
    status = 503


def now(timespec: str = "seconds") -> str:
    return datetime.now(timezone.utc).isoformat(timespec=timespec)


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


def build_embedder(model: ModelSettings, settings: Settings):
    """The dense embedder and the sparse encoder of a model, in a process of its own. A local model
    loads for seconds: the service does it in the background, and answers ``status`` meanwhile."""
    from .worker import Worker
    worker = Worker(model, settings.sparse, str(models_folder(settings)))
    return worker, worker.sparse


class LockedStore:
    """A store whose every call holds one lock: a search may run while a push writes (§3.4)."""

    def __init__(self, store, lock):
        self._store, self._lock = store, lock
        self.capabilities = store.capabilities

    def together(self, collection: str):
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


def build_store(settings: Settings):
    from .qdrant_store import QdrantVectorStore
    if settings.qdrant_url:
        key = os.environ.get(settings.qdrant_key_env, "") if settings.qdrant_key_env else ""
        if settings.qdrant_key_env and not key:
            raise Refused(f"the qdrant server's key is read from ${settings.qdrant_key_env}, which is not set")
        return QdrantVectorStore(url=settings.qdrant_url, api_key=key or None)
    folder = settings.home / "index"                      # the stores' alone (§3.3)
    folder.mkdir(parents=True, exist_ok=True)
    return Folders(folder)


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
        self.tasks: Dict[str, Task] = {}
        self.busy: Dict[Tuple[str, str], str] = {}               # (source, collection) → task id
        self.refreshed: Dict[Tuple[str, str, str], float] = {}   # when each checkout was last read, by a model
        self.reads = threading.Condition()                       # of the two below
        self.readings: Dict[Tuple[str, str, str], Reading] = {}  # the sources being read: one task at a time each
        self.failed: Dict[Tuple[str, str, str], str] = {}        # why the last read of a source failed
        self.store = None
        self.prepared, self.broken = threading.Event(), ""       # the store opened, or why it did not
        self.preparing = threading.Lock()
        self.closed = threading.Event()
        self.ids: Dict[str, str] = {}                            # each collection's model, as the store records it
        self.models: Dict[ModelSettings, Model] = {}
        self.apart: Set[Model] = set()                           # let go as a call took them, and another has their place
        self.source_models = source_models(settings) if server else {}
        self.default = self._entry(model_of(settings))           # of a call that names none, and of a server

    # -- life ----------------------------------------------------------------------------------

    def open(self) -> None:
        store = build_store(self.settings)
        self.store = store if isinstance(store, Folders) else LockedStore(store, threading.RLock())

    def load(self) -> None:
        """Load the default model, in the background: ``status`` answers meanwhile (§3.8)."""
        self.default.start()

        def rest():
            while not self.closed.wait(REST_EVERY):
                self.rest(models.UNUSED)
        threading.Thread(target=rest, name="cortex-memory-rest", daemon=True).start()

    def rest(self, unused: float) -> None:
        """Let go of the models and the stores that nothing used for ``unused`` seconds, and of their keys."""
        for wanted, model in list(self.models.items()):
            kept = model is self.default or wanted in self.source_models.values() or model.broken and not wanted.key
            if model.rest(unused) and not kept:                # one that failed still says why, but keeps no key
                with self.lock:                                # a call may have started it again as its process ended
                    if model.out and self.models.get(wanted) is model:
                        del self.models[wanted]
        for model in list(self.apart):
            if model.rest(unused):
                self.apart.discard(model)
        if isinstance(self.store, Folders):
            self.store.rest(unused)
        gc.collect()

    def _prepare(self) -> None:
        """Once, before any model: an index of 1.11 is moved, and what a removed folder held is forgotten."""
        with self.preparing:
            if self.prepared.is_set() and not self.broken:
                return
            try:
                if self.server:
                    self._outdate()
                if isinstance(self.store, Folders):
                    self.store.prepare(**dict(records=self._records(), sparse=self.settings.sparse != "off", lost=self._lost,
                                              moved=self._moved) if self.server else {})
                if self.server:
                    self._moved()                              # on a qdrant server, or with no folder to move
                there = {info.name for info in self.store.collections()}
                for name in [] if self.server else set(self.holdings()) - there:
                    self._forget(collection=name)
                self.broken = ""
            except Exception as error:
                self.broken = str(error)
                raise
            finally:
                self.prepared.set()

    def _outdate(self) -> None:
        """Drop what 1.11 made older by running again: of each source it recorded, the text and the record of
        every collection but its own, unless at the commit it recorded last. Before all that dates its records: one cut
        short is taken again. On a qdrant server, a source's other refs are another machine's."""
        with self.lock:
            data = self.state()
            since = {sid: (row["ref"], row["commit"]) for sid, row in sorted(
                (item for rows in data.values() for item in rows.items() if "at" not in item[1]),
                key=lambda item: item[1]["indexed_at"])}
            older = [(name, sid) for name, rows in data.items() for sid, row in rows.items()     # a spec has no commit
                     if "at" in row and sid in since and (row["ref"], row["commit"]) != since[sid]]
            there = {info.name for info in self.store.collections()} if older else ()
            for name, sid in older:
                if name in there:
                    self.store.delete(name, where=Filter((Match("source", sid), Match("ref", data[name][sid]["ref"]))))
                del data[name][sid]
            if older:
                write_json(self.state_file, data)

    def _records(self) -> Records:
        """What this server records, for the folder that 1.11 left: a record of 1.11 has no ``at``."""
        return {name: {(sid, row["ref"]): "at" not in row for sid, row in rows.items() if not row.get("lost")}
                for name, rows in self.state().items()}

    def _lost(self, sources: Iterable[Tuple[str, str]]) -> None:
        """Record, by collection, the sources whose text is not kept: they say so until they are pushed again."""
        with self.lock:
            data = self.state()
            for name, source_id in sources:
                row = data[name][source_id]
                row.update(lost=True, commit="", at=row.get("at", row["indexed_at"]))
            write_json(self.state_file, data)

    def _moved(self) -> None:
        """Every record is this version's now."""
        with self.lock:
            data = self.state()
            undated = [row for rows in data.values() for row in rows.values() if "at" not in row]
            for row in undated:
                row["at"] = row["indexed_at"]
            if undated:
                write_json(self.state_file, data)

    def _opened(self) -> None:
        """Wait a while for the store, as for a model. One that did not open is tried again."""
        if self.prepared.is_set() and not self.broken:
            return

        def prepare():
            with suppress(Exception):                          # told below
                self._prepare()
        preparing = threading.Thread(target=prepare, name="cortex-memory-prepare", daemon=True)
        preparing.start()
        preparing.join(MODEL_WAIT)
        if preparing.is_alive():
            raise Loading(f"{COPYING} — ask again in a while")
        if self.broken:
            raise VectorStoreError(f"the index did not open — {self.broken}")

    def _load(self, model: Model) -> Indexer:
        self._prepare()
        with self.lock:                                        # let go between its call and here: `rest` finds it again
            if self.models.setdefault(model.wanted, model) is not model:
                self.apart.add(model)
        embedder, sparse = build_embedder(model.wanted, self.settings)
        try:
            indexer = Indexer(self.store, embedder, sparse)
            if not self._model_id(model.collection):
                indexer.ensure()
            if not self.server and not self.store.count(model.collection):
                self._forget(collection=model.collection)
        except Exception:
            getattr(embedder, "close", lambda: None)()
            raise
        return indexer

    def close(self) -> None:
        self.closed.set()
        self.turns.close()
        for model in [*self.models.values(), *self.apart]:
            model.rest(0.0)
        if self.store is not None:
            try:
                self.store.close()
            except Exception:
                pass

    @property
    def working(self) -> bool:
        """Whether a task or a source's read runs: the service does not stop meanwhile."""
        return bool(self.readings) or any(t.state == "running" for t in list(self.tasks.values()))

    def _entry(self, wanted: ModelSettings) -> Model:
        with self.lock:
            if wanted not in self.models:
                self.models[wanted] = Model(wanted, self._load)
            return self.models[wanted]

    def _given(self, raw: Any, *, sends: bool = False) -> Optional[ModelSettings]:
        """The model that a call names; none for 1.11's clients, which get the service's — unless it is an
        external one and the call ``sends`` it text: that provider is the choice of who started the service."""
        if raw is None:
            if sends and not self.server and self.default.wanted.url:
                raise Refused("this call names no model, and the service's is an external one, which it did not choose: "
                              "update cortex-memory where the call comes from; an IDE left open is to be restarted")
            return None
        if self.server:
            raise Refused("a server chooses the model of each source: a call names none")
        try:
            return model_settings(raw, testing=self.settings.testing)
        except SettingsError as error:
            raise Refused(str(error)) from None

    def _wanted(self, source: Source, given: Optional[ModelSettings] = None) -> Model:
        """The model a source is to be read with, and searched by once it was."""
        wanted = self.source_models.get(source.id) or given
        return self._entry(wanted) if wanted else self.default

    @staticmethod
    def _refuse(model: Model) -> None:
        """Raise why ``model`` cannot answer, when it cannot."""
        if model.state == "loading" and not model.failure:
            raise Loading(f"the model {model.id} is still loading: the first time, it is downloaded, which takes "
                          "minutes — ask again once `cortex-memory status` says it is ready")
        if not model.loaded:
            raise EmbedderError(f"the model {model.id} failed to load — {model.failure}; once that is put right, ask again")

    @staticmethod
    def _why(model: Model) -> str:
        """Why the sources of a model that failed do not answer, though another may hold them."""
        return f"its model {model.id} failed to load — {model.failure}"

    @contextmanager
    def ready(self, model: Optional[Model] = None, *, background: bool = False) -> Iterator[Indexer]:
        """The model's indexer, once it is loaded: a request waits for it a while, what runs in the
        ``background`` as long as a first download takes."""
        model = (model or self.default).start()
        model.wait(None if background else MODEL_WAIT)
        self._refuse(model)
        with model.using() as indexer:
            yield indexer

    def _model_id(self, collection: str) -> str:
        """The model of a collection; nothing for one the store does not hold."""
        if collection not in self.ids:
            self.ids.update({info.name: info.model_id for info in self.store.collections()})
        return self.ids.get(collection, "")

    def _stand_in(self, collection: str) -> Optional[ModelSettings]:
        return stand_in(self._model_id(collection), self.settings.testing)

    def _answering(self, collection: str, wanted: Model) -> Model:
        """The model of a collection that ``_place`` gave."""
        return wanted if collection == wanted.collection else self._entry(self._stand_in(collection))

    # -- state ---------------------------------------------------------------------------------

    @property
    def state_file(self) -> Path:
        return self.settings.home / ("state.json" if self.server else "checkouts.json")

    def state(self) -> dict:
        with self.lock:                                 # Windows replaces no file that another thread reads
            return read_json(self.state_file, {})

    def held(self, source_id: str, collection: str) -> Optional[dict]:
        """On a server, what it records of a source that a collection holds."""
        row = self.state().get(collection, {}).get(source_id)
        return None if row and row.get("lost") else row

    def _record(self, source: Source, collection: str, commit: str, skipped: dict) -> None:
        with self.lock:
            data = self.state()
            data.setdefault(collection, {})[source.id] = {
                "ref": source.ref, "commit": commit, "kind": source.kind,
                "spec_version": source.spec_version, "indexed_at": now(), "at": now("microseconds"), "skipped": skipped}
            write_json(self.state_file, data)

    # -- the sources read whole ----------------------------------------------------------------

    @property
    def whole_file(self) -> Path:
        return self.settings.home / "whole.json"

    def whole(self, collection: str) -> set:
        """The sources a collection holds whole, by id and ref."""
        return {(key[0], row["ref"]) for key, row in self.holdings().get(collection, {}).items()}

    def _key(self, source: Source) -> Tuple[str, str]:
        """What names a source in a request: a client knows no server's ref, which holds one a source."""
        return source.id, "" if self.server else source.ref

    def holdings(self) -> Dict[str, Dict[Tuple[str, str], dict]]:
        """By collection, the sources it holds whole: each one's row, its ref and since when, by ``_key``."""
        if self.server:
            return {name: {(sid, ""): {"at": row["indexed_at"], **row} for sid, row in rows.items() if not row.get("lost")}
                    for name, rows in self.state().items()}
        with self.lock:
            data = read_json(self.whole_file, {})
        return {name: {(row["id"], row["ref"]): {**row, "at": row["read_at"]} for row in rows}
                for name, rows in data.items()}

    def _place(self, source: Source, holdings: Mapping[str, Mapping], wanted: Model) -> Tuple[Optional[Source], str]:
        """Where a source answers from: the wanted model's collection when the source is whole there, else,
        of the other local models', the one that was read whole last; "" when there is none (§9). With it,
        the source as it is held: on a server, its ref is the record's, and ``None`` was never pushed."""
        found = {name: rows[self._key(source)] for name, rows in holdings.items() if self._key(source) in rows}
        usable = [name for name in found if self._stand_in(name)]
        latest = max(usable or found, key=lambda name: (found[name]["at"], name), default="")
        name = wanted.collection if wanted.collection in found else latest
        if self.server:
            row = found.get(name)
            source = row and Source(source.id, row["kind"], "", row["ref"], row.get("spec_version", ""))
        return source, name if name == wanted.collection or usable else ""

    def _needed(self, keys: Iterable[Tuple[str, str]], *, counted: bool = True) -> Set[str]:
        """The collections that read one of the sources last: another holds nothing of it that is newer. Of a
        source that none is known to hold whole, as each just after 1.11, those that hold something: each is
        opened to be ``counted``."""
        found, there = set(), [info.name for info in self.store.collections()]
        for key in keys:
            at = {name: rows[key]["at"] for name, rows in self.holdings().items() if key in rows}
            found |= {name for name in at if at[name] == max(at.values())} if at else {
                name for name in there if counted and self.store.count(name, Filter((Match("source", key[0]), Match("ref", key[1]))))}
        return found

    def _forget(self, gone=lambda key: True, *, collection: str = "") -> None:
        """Local sources that are whole no longer, in every collection or in one."""
        with self.lock:
            data = read_json(self.whole_file, {})
            for name in [collection] if collection else list(data):
                data[name] = [row for row in data.get(name, []) if not gone((row["id"], row["ref"]))]
            write_json(self.whole_file, {name: rows for name, rows in data.items() if rows})

    def _record_whole(self, source: Source, collection: str) -> None:
        with self.lock:
            data = read_json(self.whole_file, {})
            rows = data.setdefault(collection, [])
            rows[:] = [row for row in rows if (row["id"], row["ref"]) != (source.id, source.ref)]
            rows.append({"id": source.id, "ref": source.ref, "read_at": now("microseconds")})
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

    def _reread(self, source: Source, role: str, alias: str, model: Model,
                docs: Optional[Sequence[str]]) -> Optional[Reading]:
        """Locally, the read of a checkout that a search needs first: the one that runs, or a new one, at
        most once every 30 seconds (§3.8). The docs roots its last ``index`` was given hold until the
        next; ``docs`` are those of a first read."""
        if self.server or not source.root or not Path(source.root).is_dir():
            return None
        reading = Reading(source, model)
        with self.reads:
            running = self.readings.get(reading.key)
            if running or time.monotonic() - self.refreshed.get(reading.key, float("-inf")) < REFRESH_EVERY:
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
            with self.ready(reading.model, background=True), self.turns.writing():      # in this order: a drop
                work(reading)                                                           # waits for no download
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
        source, collection, began = reading.source, reading.model.collection, time.monotonic()
        with self.ready(reading.model) as indexer:
            try:
                plan = indexer.plan(source, working_tree(source), docs=docs, rebuild=rebuild)
            except SourceError as error:                       # of the project's sources, which one
                raise SourceError(f"{source.id}: {error}") from None
            if rebuild:
                self._forget(lambda key: key == (source.id, source.ref), collection=collection)
            self._write(indexer, reading, plan, first=rebuild or (source.id, source.ref) not in self.whole(collection))
        self._remember(project, source, role, alias, docs, reading.report)
        self._record_whole(source, collection)
        self.refreshed[reading.key] = began                    # an edit made since is read by the next

    def _write(self, indexer: Indexer, reading: Reading, plan, *, first: bool) -> None:
        rank = FIRST_READ if first else REREAD
        reading.report = indexer.write(plan, turn=lambda left: self.turns.batch((rank, left)), progress=reading.progress)

    def _indexing(self, sources: Sequence[Tuple[Source, str, str, Model]]) -> Tuple[Dict[Tuple[str, str, str], dict], dict]:
        """The sources being read among ``sources``, each by its model — every one when none is named —, and
        how far each is; then what the collections hold, looked at second: a source read whole meanwhile is
        there."""
        named = {(*self._key(source), model.collection): (role, alias) for source, role, alias, model in sources}
        with self.reads:
            readings = list(self.readings.values())
        holdings, rows = self.holdings(), {}
        for reading in sorted(readings, key=lambda r: r.key):
            key = (*self._key(reading.source), reading.model.collection)
            if named and key not in named:
                continue
            role, alias = named.get(key, ("", ""))
            rows[key] = {"id": reading.source.id, "ref": reading.source.ref, "role": role, "alias": alias,
                         "model": reading.model.id,
                         "answers": bool(self._place(reading.source, holdings, reading.model)[1]), "done": reading.done,
                         "total": reading.total, "seconds_left": reading.seconds_left,
                         "error": self.failed.get(reading.key, "")}
        return rows, holdings

    def _without_text(self) -> Dict[str, Source]:
        """On a server, by id, the sources whose text a collection did not keep, as they were recorded."""
        rows = [item for rows in self.state().values() for item in rows.items() if item[1].get("lost")] if self.server else []
        return {sid: Source(sid, row["kind"], "", row["ref"], row.get("spec_version", "")) for sid, row in rows}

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
               classes: Sequence[str] = (), model: Any = None) -> dict:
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
        began, given = time.monotonic(), self._given(model, sends=True)
        wired = [(*row, self._wanted(row[0], given)) for row in map(wire_source, sources)]
        self._await(wired, began)
        deadline = max(began + REFRESH_WAIT, time.monotonic() + REFRESH_LEAST)
        reads = [self._reread(*row, raw.get("docs")) for row, raw in zip(wired, sources)]
        for reading in filter(None, reads):
            if reading.ended.wait(max(0.0, deadline - time.monotonic())) and reading.failure:
                raise reading.failure
        indexing, holdings = self._indexing(wired)
        asked: Dict[str, Dict[Tuple[str, str], Tuple[Source, str, str]]] = {}      # each source, of one collection
        first, away, answering, gone = set(), [], {}, self._without_text()
        for source, role, alias, wanted in wired:
            key, lost = (*self._key(source), wanted.collection), gone.get(source.id)
            source, collection = self._place(source, holdings, wanted)
            if source is None and lost and key not in indexing:
                source = lost
            elif source is None or not (collection or self.server):
                continue                                         # never pushed, or being read: nothing to search
            found = answering[collection] = self._answering(collection, wanted) if collection else None
            if found and not found.loaded and not wanted.broken:     # not loaded for one that failed, and is back since
                found.start().wait(began + MODEL_WAIT - time.monotonic())
            if found and found.loaded and not wanted.broken:
                asked.setdefault(collection, {})[source.id, source.ref] = (source, role, alias)
                first |= {collection} & {wanted.collection}
                continue
            away += [wanted] if found is wanted or wanted.broken else []
            broken = next((model for model in (wanted, found) if model and model.broken), None)
            why = LOST if source is lost else self._why(broken) if broken else \
                f"its model {found.id} is {found.state}" if found else "it was not pushed again since the change of model"
            row = indexing.setdefault(key, {
                "id": source.id, "ref": source.ref, "role": role, "alias": alias, "model": wanted.id, "done": None,
                "total": None, "seconds_left": None, "error": ""})
            row.update(answers=False, error=row["error"] or why)
        if away and not asked:
            self._refuse(away[0])
        lists = [self._hits(answering[name], query, asked[name], limit, tuple(classes))
                 for name in sorted(asked, key=lambda name: (name not in first, name))]
        # Cosines of two models do not compare: their lists merge by rank, the wanted model's first (§9).
        hits = [hit for rank in zip_longest(*lists) for hit in rank if hit]
        return {"hits": hits[:limit], "indexing": list(indexing.values())}

    def _await(self, sources: Sequence[Tuple[Source, str, str, Model]], began: float) -> None:
        """Load what the sources answer from, and wait for it: 30 seconds, or 5 for a model that no source
        waits for but one that another answers for meanwhile, or that was never read. Locally, a model that
        failed refuses the search, since the call named it; one that still loads, when no other answers. On a
        server, it holds back only the sources that are to be read with it."""
        wanted = {model for *_, model in sources}
        for model in wanted:
            model.start()
        self._opened()
        for model in wanted:
            if model.broken:                                    # it is tried again
                model.wait(began + REFRESH_WAIT - time.monotonic())
        holdings, others, alone, unread = self.holdings(), set(), set(), set()
        for source, _, _, model in sources:
            held, collection = self._place(source, holdings, model)
            if collection and collection != model.collection:
                if not model.broken:                            # else it would answer nothing
                    others.add((self._answering(collection, model).start(), model))
            elif held is not None:                              # else never pushed: nothing waits for it
                (alone if collection else unread).add(model)
        if not others and not alone:                            # nothing answers: it is worth the wait
            alone = unread
        for model, instead_of in others:                        # started with the wanted ones: they load side by side
            while not instead_of.broken and (left := began + MODEL_WAIT - time.monotonic()) > 0:
                if model.wait(min(left, 0.1)):
                    break
        for model in wanted:
            model.wait(began + (MODEL_WAIT if model in alone else REFRESH_WAIT) - time.monotonic())
            if not self.server and (not others or model.broken):
                self._refuse(model)

    @staticmethod
    def _hits(model: Model, query: str, asked: Mapping[Tuple[str, str], Tuple[Source, str, str]], limit: int,
              classes: Sequence[str]) -> List[dict]:
        found = []
        with model.using() as indexer:
            hits = indexer.search(query, [source for source, _, _ in asked.values()], limit=limit, classes=classes)
        for hit in hits:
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
            "mode": "server" if self.server else "local", "model": self.default.id, "model_state": self.default.state,
            "sparse": self.settings.sparse,
            "tasks": [t.view() for t in list(self.tasks.values()) if t.state == "running"],
        }

    def status(self, sources: Sequence[Mapping[str, Any]] = (), *, model: Any = None) -> dict:
        """Answers before a model is loaded, and loads none. ``model`` is the call's, or the default."""
        from .qdrant_store import LOCAL_POINTS_MARK
        given = self._given(model)
        named = self._entry(given) if given else self.default
        wired = [(*row, self._wanted(row[0], given)) for row in map(wire_source, sources)]
        home = self.settings.home
        data: Dict[str, Any] = {
            **self.brief(), "model": named.id, "model_state": named.state, "models": self._in_memory(),
            "collections": [], "sources": [], "warnings": [], "indexing": [],
            "disk": {"index": None if self.settings.qdrant_url else on_disk(home / "index"),
                     "models": on_disk(models_folder(self.settings))}}
        if not self.server:
            data["service"] = {"pid": os.getpid(), "started": self.started, "home": str(home)}
        if self.broken or not self.prepared.is_set():
            data["warnings"] += [f"the index did not open — {self.broken}"] if self.broken else \
                [COPYING] if (home / "index" / OLD).is_dir() else []
            return data
        indexing, holdings = self._indexing(wired)
        data["indexing"] = list(indexing.values())
        known = [(*row, self._wanted(row[0], given)) for row in self._all_sources()]
        current = {named.collection, *(row[-1].collection for row in known)}
        needed = current | self._needed(self._key(row[0]) for row in known) | self._needed(
            (self._key(row[0]) for row in wired), counted=False)
        infos = self.store.collections()
        for info in infos:
            data["collections"].append({"name": info.name, "model": info.model_id, "points": info.points,
                                        "current": info.name in current})
            if not self.server and info.points >= 0.9 * LOCAL_POINTS_MARK:
                data["warnings"].append(f"{info.name} holds {info.points} points: embedded mode searches by "
                                        f"brute force, and qdrant warns past {LOCAL_POINTS_MARK} — a server "
                                        "is the answer (CORTEX_MEMORY_URL)")
            if info.name not in needed:
                data["warnings"].append(f"{info.name} is a model's that read none of the sources last: " + (
                    "drop it on the qdrant server once no machine uses it" if self.settings.qdrant_url
                    else "nothing reads it any more" if self.server
                    else "`cortex-memory index --drop-stale` drops it"))
        data["warnings"] += [f"{entry.id} did not load, and its sources do not answer — {entry.failure}" for entry in
                             list(self.models.values()) if entry is not named and entry.broken
                             and entry.collection in needed | {row[-1].collection for row in wired}]
        there, gone = {info.name for info in infos}, self._without_text()
        for source, role, alias, wanted in wired or known:
            lost, (source, collection) = gone.get(source.id), self._place(source, holdings, wanted)
            if source is None and not lost:
                continue                                         # never pushed
            source, at = source or lost, collection or wanted.collection
            other = self.models.get(self._stand_in(collection)) if collection not in ("", wanted.collection) else None
            broken = next((model for model in (wanted, other) if model and model.broken), None)
            row = {"id": source.id, "ref": source.ref, "role": role, "alias": alias, "wanted": wanted.id,
                   "model": self._model_id(collection) if collection and not broken else "",      # the one that answers
                   "error": LOST if source is lost else self._why(broken) if broken else ""}
            for cls in CLASSES:
                row[cls] = self.store.count(at, Filter((
                    Match("source", source.id), Match("ref", source.ref), Match("class", cls)))) if at in there else 0
            records = [rows[self._key(source)] for name, rows in holdings.items()
                       if self._key(source) in rows and collection in ("", name)]          # with no answer, the last push
            found = max(records, key=lambda row: row["at"], default=None) if self.server else self._recorded(source)
            if found:                                          # else: named here, and never read yet
                row.update({k: found[k] for k in ("commit", "indexed_at", "skipped") if k in found})
            data["sources"].append(row)
        return data

    def _in_memory(self) -> List[dict]:
        """The models in memory, or on their way: what each takes, and for how long nothing used it."""
        return [{"model": model.id, "state": model.state, "resident": model.resident(),
                 "unused": round(time.monotonic() - model.used)}
                for model in list(self.models.values()) if model.state in ("loading", "ready")]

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
                    docs: Optional[Sequence[str]] = None, rebuild: bool = False, model: Any = None) -> Task:
        if self.server:
            raise Refused("a server takes pushes of commits, not checkouts: `cortex-memory index` with "
                          "CORTEX_MEMORY_URL pushes")
        wire_docs(docs)
        wanted = self._entry(self._given(model, sends=True) or self.default.wanted)
        resolved = [wire_source(raw) for raw in sources]
        for source, _, _ in resolved:
            if not source.root or not Path(source.root).is_dir():
                raise Refused(f"{source.id}: its checkout {source.root!r} is not a folder of this machine")
        task = Task(uuid.uuid4().hex, "index", total=len(resolved))

        def read(source: Source, role: str, alias: str) -> Reading:
            reading = Reading(source, wanted)

            def work(reading: Reading) -> None:
                self._read(reading, project, role, alias, docs, rebuild=rebuild)

            def run() -> None:
                self._enter(reading)
                self._run(reading, work)
            self._in_background(run)
            return reading

        def work(task: Task) -> None:
            with self.ready(wanted, background=True):
                pass                                           # one that does not load is said once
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

    def drop_stale(self, *, model: Any = None) -> dict:
        """Locally: the points of checkouts whose folder is gone, the spec sources no checkout indexed here
        still reads, and the collections that read none of the sources last, but the call's model's. On a
        qdrant server, which other machines may share, the first alone: the rest may be theirs."""
        if self.server:
            raise Refused("on a server, `--drop-source` removes a source; `--drop-stale` is local")
        wanted = self._entry(self._given(model) or self.default.wanted)
        self._opened()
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
            needed = {wanted.collection} | self._needed(key for key, alive in live.items() if alive)
            mine = {wanted.collection, *self.holdings()}
            for info in self.store.collections():
                if shared and info.name not in mine:
                    continue
                if not shared and info.name not in needed:
                    self._drop_collection(info.name)
                    dropped["collections"].append(info.name)
                    continue
                dead = {key for key, alive in live.items() if not alive and (key[1] or not shared)}
                if not shared:                 # and those no recorded checkout names, as a spec that no project reads
                    dead |= {(p["source"], p["ref"]) for _, p in self.store.points(info.name)} - {k for k in live if live[k]}
                for sid, ref in sorted(dead):
                    self.store.delete(info.name, where=Filter((Match("source", sid), Match("ref", ref))))
                    dropped["sources"] += {f"{sid} ({ref or 'spec'})"} - set(dropped["sources"])
            write_json(self.state_file, data)
            self._forget(lambda key: not live.get(key, False))
            self.refreshed = {}                                # what was dropped is read again when searched
        return dropped

    def _drop_collection(self, name: str) -> None:
        for model in list(self.models.values()):
            if model.collection == name:
                model.rest(0.0)
        self.store.drop_collection(name)
        self._forget(collection=name)
        self.ids.pop(name, None)

    # -- a server's pushes ---------------------------------------------------------------------

    def sections(self, source_id: str) -> dict:
        """A source's sections in its model's collection — keys, classes and hashes — and what is recorded."""
        model = self._wanted(Source(source_id, "git", "", ""))
        with self.ready(model) as indexer:
            found = self.held(source_id, model.collection) if self.server else None
            if found is None:
                return {"held": False, "ref": None, "commit": None, "sections": []}
            existing = indexer.held(Source(source_id, found["kind"], "", found["ref"], found.get("spec_version", "")))
        return {"held": True, "ref": found["ref"], "commit": found["commit"],
                "sections": [{"path": k[0], "heading": list(k[1]), "occurrence": k[2], "hash": v[0], "cls": v[2]}
                             for k, v in sorted(existing.items())]}

    def push(self, body: Mapping[str, Any]) -> Task:
        """Check a push, take its lock, and apply it as a task (§3.4, *Pushing to a server*)."""
        if not self.server:
            raise Refused("a push goes to a server: the local service reads checkouts itself")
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
        model = self._wanted(source)
        key = (source.id, model.collection)
        with self.ready(model) as indexer, self.lock:
            if key in self.busy:
                raise Conflict(f"{source.id}: a push of it is running (task {self.busy[key]}); try again once it ended")
            found = self.held(source.id, model.collection)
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
            with self.ready(model) as indexer:
                self._write(indexer, reading, indexer.plan_listed(source, listed), first=found is None)
            self._record(source, model.collection, commit, skipped)      # once every section is written, and only then

        def work(task: Task) -> None:
            reading = Reading(source, model, task=task)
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
        self._opened()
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
