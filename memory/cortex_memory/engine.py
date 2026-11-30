"""What the service does, apart from HTTP (ADR-016 §3.4, §3.8): it alone opens the store and
loads the model, indexes, searches, and applies pushes.

Two modes. **Local**: the service of one machine; it reads the checkouts it is named, records them
in ``checkouts.json``, and re-reads them before a search. **Server**: a team's; it holds committed
text only, one ref per source at one commit, recorded per collection in ``state.json``, and takes
pushes as tasks under a lock (§3.4, *Pushing to a server*).
"""

from __future__ import annotations

import json
import os
import threading
import time
import traceback
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from cortex_core.vectors import Filter, Match, VectorStoreError

from . import __version__
from .indexer import Indexer, Listed, MissingText, Report, collection_name
from .settings import DEFAULT_MODEL, DEFAULT_WINDOW, SPARSE_CHOICES, TESTING_EMBEDDER, Settings
from .sources import Source, SourceError, working_tree

API_VERSION = 1
REFRESH_EVERY = 30.0                  # seconds between two re-reads of a local checkout (§3.8)
MAX_LIMIT = 50
CLASSES = ("cascade", "docs")
KINDS = ("git", "spec", "local")


class Refused(Exception):
    """A request the service refuses: 400, with what to do."""
    status = 400


class Conflict(Refused):
    """A push that does not apply as it stands: 409 — read the server's list again."""
    status = 409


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


# -- the model and the store, from the settings ------------------------------------------------

def build_embedder(settings: Settings):
    """The dense embedder and the sparse encoder the settings name. The local model loads for
    seconds: the service does it in the background, and answers ``status`` meanwhile."""
    language = SPARSE_CHOICES[settings.sparse]
    cache = settings.models or str(settings.home / "models")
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
                                            window=settings.embedder_window or 512,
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

    def __getattr__(self, name):
        attr = getattr(self._store, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            with self._lock:
                result = attr(*args, **kwargs)
                return list(result) if name == "points" else result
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


def describe_model(settings: Settings) -> str:
    """The model the settings name, before it is loaded."""
    if settings.embedder == "openai-compatible":
        return f"openai-compatible:{settings.embedder_url}/{settings.embedder_model}"
    if settings.embedder == TESTING_EMBEDDER:
        return "testing"
    model = settings.embedder_model or DEFAULT_MODEL
    window = settings.embedder_window or (DEFAULT_WINDOW if not settings.embedder_model else "")
    return f"fastembed:{model}" + (f"@{window}" if window else "")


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

def wire_source(raw: Mapping[str, Any]) -> Tuple[Source, str, str]:
    """A source as a request names it, with its role and its alias in the caller's project."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get("id"), str) or not raw["id"]:
        raise Refused("each source is an object with its `id`")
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
        self.lock = threading.RLock()           # the state files, the locks of pushes
        self.writing = threading.RLock()        # one index, push or drop at a time
        self.store_lock = threading.RLock()     # every call to the store
        self.tasks: Dict[str, Task] = {}
        self.busy: Dict[Tuple[str, str], str] = {}          # (source, collection) → task id
        self.refreshed: Dict[Tuple[str, str], float] = {}
        self.ready = threading.Event()
        self.failure = ""
        self.store = None
        self.indexer: Optional[Indexer] = None
        self.model = describe_model(settings)

    # -- life ----------------------------------------------------------------------------------

    def open(self) -> None:
        self.store = LockedStore(build_store(self.settings), self.store_lock)

    def load(self) -> None:
        """Load the model, in the background: ``status`` answers meanwhile (§3.8)."""
        def run():
            try:
                embedder, sparse = build_embedder(self.settings)
                indexer = Indexer(self.store, embedder, sparse)
                indexer.ensure()
                self.indexer = indexer
                self.model = embedder.model_id
            except Exception as error:                     # the reason goes to status
                self.failure = f"{type(error).__name__}: {error}"
            finally:
                self.ready.set()
        threading.Thread(target=run, name="cortex-memory-load", daemon=True).start()

    def close(self) -> None:
        if self.store is not None:
            try:
                self.store.close()
            except Exception:
                pass

    def require(self) -> Indexer:
        self.ready.wait()
        if self.failure or self.indexer is None:
            raise Refused(f"the model failed to load: {self.failure}")
        return self.indexer

    @property
    def collection(self) -> str:
        return self.indexer.collection if self.indexer else ""

    # -- state ---------------------------------------------------------------------------------

    @property
    def state_file(self) -> Path:
        return self.settings.home / ("state.json" if self.server else "checkouts.json")

    def state(self) -> dict:
        return read_json(self.state_file, {})

    def held(self, source_id: str) -> Optional[dict]:
        """On a server, what it records of a source in the current collection."""
        return self.state().get(self.collection, {}).get(source_id)

    def _record(self, source: Source, commit: str) -> None:
        with self.lock:
            data = self.state()
            data.setdefault(self.collection, {})[source.id] = {
                "ref": source.ref, "commit": commit, "kind": source.kind,
                "spec_version": source.spec_version, "indexed_at": now()}
            write_json(self.state_file, data)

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

    def _progress(self, task: Task):
        def update(done: int, total: int) -> None:
            task.done, task.total = done, total
        return update

    # -- searching -----------------------------------------------------------------------------

    def _resolve(self, sources: Sequence[Mapping[str, Any]]) -> List[Tuple[Source, str, str]]:
        resolved = []
        for raw in sources:
            source, role, alias = wire_source(raw)
            if self.server:
                found = self.held(source.id)
                if found is None:
                    continue                                  # not pushed: nothing to search
                source = Source(source.id, found["kind"], "", found["ref"], found.get("spec_version", ""))
            resolved.append((source, role, alias))
        return resolved

    def _refresh(self, source: Source) -> None:
        """Locally, re-read a checkout before a search, at most once every 30 seconds (§3.8)."""
        if self.server or not source.root or not Path(source.root).is_dir():
            return
        key = (source.id, source.ref)
        if time.time() - self.refreshed.get(key, 0.0) < REFRESH_EVERY:
            return
        with self.writing:
            if time.time() - self.refreshed.get(key, 0.0) < REFRESH_EVERY:
                return
            self.require().index(source, working_tree(source), docs=self.settings.docs)
            self.refreshed[key] = time.time()

    def search(self, query: str, sources: Sequence[Mapping[str, Any]], *, limit: int = 8,
               classes: Sequence[str] = ()) -> List[dict]:
        if not isinstance(query, str) or not query.strip():
            raise Refused("a search needs a query")
        if not isinstance(limit, int) or not 0 < limit <= MAX_LIMIT:
            raise Refused(f"`limit` is between 1 and {MAX_LIMIT}, not {limit!r}")
        unknown = [c for c in classes if c not in CLASSES]
        if unknown:
            raise Refused(f"`class` is cascade, docs or both, not {unknown[0]!r}")
        if not sources:
            raise Refused("a search names the sources to search in")
        indexer = self.require()
        resolved = self._resolve(sources)
        if not resolved:
            return []
        for source, _, _ in resolved:
            self._refresh(source)
        roles = {(s.id, s.ref): (role, alias) for s, role, alias in resolved}
        hits = indexer.search(query, [s for s, _, _ in resolved], limit=limit, classes=tuple(classes))
        found = []
        for hit in hits:
            p = hit.payload
            role, alias = roles.get((p["source"], p["ref"]), ("", ""))
            if (p["source"], p["ref"]) not in roles:
                continue                  # a source and a ref of two different checkouts (§3.8)
            found.append({
                "text": p["text"], "source": p["source"], "role": role, "alias": alias, "path": p["path"],
                "heading": list(p["heading"]), "class": p["class"], "spec_version": p.get("spec_version", ""),
                "score": hit.score, "dense_score": hit.dense_score, "sparse_rank": hit.sparse_rank,
                "sparse_score": hit.sparse_score,
            })
        return found

    # -- status --------------------------------------------------------------------------------

    def status(self, sources: Sequence[Mapping[str, Any]] = ()) -> dict:
        """Answers before the model is loaded: joining the service never waits for it."""
        from .qdrant_store import LOCAL_POINTS_MARK
        loaded = self.ready.is_set() and not self.failure and self.indexer is not None
        data: Dict[str, Any] = {
            "version": __version__, "api": API_VERSION, "instance": self.instance,
            "mode": "server" if self.server else "local", "model": self.model,
            "model_state": "ready" if loaded else ("failed: " + self.failure if self.failure else "loading"),
            "sparse": self.settings.sparse, "collections": [], "sources": [], "warnings": [],
            "tasks": [t.view() for t in self.tasks.values() if t.state == "running"],
        }
        if self.store is None:
            return data
        infos = self.store.collections()
        for info in infos:
            data["collections"].append({"name": info.name, "model": info.model_id, "points": info.points,
                                        "current": loaded and info.name == self.collection})
            if not self.server and info.points >= 0.9 * LOCAL_POINTS_MARK:
                data["warnings"].append(f"{info.name} holds {info.points} points: embedded mode searches by "
                                        f"brute force, and qdrant warns past {LOCAL_POINTS_MARK} — a server "
                                        "is the answer (CORTEX_MEMORY_URL)")
            if loaded and info.name != self.collection:
                data["warnings"].append(f"{info.name} is another model's: `cortex-memory index --drop-stale` drops it")
        if not loaded:
            return data
        wanted = self._resolve(sources) if sources else self._all_sources()
        state = self.state().get(self.collection, {}) if self.server else {}
        for source, role, alias in wanted:
            row = {"id": source.id, "ref": source.ref, "role": role, "alias": alias}
            for cls in CLASSES:
                row[cls] = self.store.count(self.collection, Filter((
                    Match("source", source.id), Match("ref", source.ref), Match("class", cls))))
            if self.server and source.id in state:
                row["commit"] = state[source.id]["commit"]
                row["indexed_at"] = state[source.id]["indexed_at"]
            data["sources"].append(row)
        return data

    def _all_sources(self) -> List[Tuple[Source, str, str]]:
        if self.server:
            return [(Source(i, r["kind"], "", r["ref"], r.get("spec_version", "")), "", "")
                    for i, r in sorted(self.state().get(self.collection, {}).items())]
        seen = {}
        for project in self.state().values():
            for raw in project.get("sources", []):
                source, role, alias = wire_source(raw)
                seen.setdefault((source.id, source.ref), (source, role, alias))
        return list(seen.values())

    # -- local indexing ------------------------------------------------------------------------

    def index_local(self, project: str, sources: Sequence[Mapping[str, Any]], *,
                    docs: Optional[Sequence[str]] = None, rebuild: bool = False) -> Task:
        if self.server:
            raise Refused("a server takes pushes of commits, not checkouts: `cortex-memory index` with "
                          "CORTEX_MEMORY_URL pushes")
        resolved = [wire_source(raw) for raw in sources]
        for source, _, _ in resolved:
            if not source.root or not Path(source.root).is_dir():
                raise Refused(f"{source.id}: its checkout {source.root!r} is not a folder of this machine")
        task = Task(uuid.uuid4().hex, "index", total=len(resolved))

        def work(task: Task) -> None:
            indexer = self.require()
            for source, role, alias in resolved:
                with self.writing:
                    report = indexer.index(source, working_tree(source),
                                           docs=docs if docs is not None else self.settings.docs, rebuild=rebuild)
                    self.refreshed[(source.id, source.ref)] = time.time()
                row = asdict(report)
                row.update(role=role, alias=alias, ref=source.ref)
                task.reports.append(row)
                task.done += 1
            with self.lock:
                data = self.state()
                data[project] = {"sources": [dict(id=s.id, kind=s.kind, root=s.root, ref=s.ref,
                                                  spec_version=s.spec_version, role=r, alias=a)
                                             for s, r, a in resolved], "indexed_at": now()}
                write_json(self.state_file, data)
        return self._start(task, work)

    def drop_stale(self) -> dict:
        """Locally: the points of checkouts whose folder is gone, the spec sources no checkout
        indexed here still reads, and the collections of other models."""
        if self.server:
            raise Refused("on a server, `--drop-source` removes a source; `--drop-stale` is local")
        indexer = self.require()
        dropped = {"checkouts": [], "sources": [], "collections": []}
        with self.writing, self.lock:
            data = self.state()
            live: Dict[Tuple[str, str], bool] = {}
            for project, entry in list(data.items()):
                gone = not Path(project).is_dir()
                for raw in entry.get("sources", []):
                    source, _, _ = wire_source(raw)
                    alive = not gone and (source.kind == "spec" or Path(source.root).is_dir())
                    live[(source.id, source.ref)] = live.get((source.id, source.ref), False) or alive
                if gone:
                    dropped["checkouts"].append(project)
                    del data[project]
            for (sid, ref), alive in sorted(live.items()):
                if not alive:
                    self.store.delete(indexer.collection, where=Filter((Match("source", sid), Match("ref", ref))))
                    dropped["sources"].append(f"{sid} ({ref or 'spec'})")
            # points of a source no recorded checkout names — a spec version no project reads any more
            for pid, payload in list(self.store.points(indexer.collection)):
                key = (payload["source"], payload["ref"])
                if key not in live:
                    self.store.delete(indexer.collection, where=Filter((Match("source", key[0]), Match("ref", key[1]))))
                    dropped["sources"].append(f"{key[0]} ({key[1] or 'spec'})")
                    live[key] = False
            for info in self.store.collections():
                if info.name != indexer.collection:
                    self.store.drop_collection(info.name)
                    dropped["collections"].append(info.name)
            write_json(self.state_file, data)
        return dropped

    # -- a server's pushes ---------------------------------------------------------------------

    def sections(self, source_id: str) -> dict:
        """A source's sections in the current collection — keys and hashes — and what is recorded."""
        indexer = self.require()
        found = self.held(source_id) if self.server else None
        if found is None:
            return {"held": False, "ref": None, "commit": None, "sections": []}
        source = Source(source_id, found["kind"], "", found["ref"], found.get("spec_version", ""))
        existing = indexer.existing(source)
        return {"held": True, "ref": found["ref"], "commit": found["commit"],
                "sections": [{"path": k[0], "heading": list(k[1]), "occurrence": k[2], "hash": v[0]}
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
            existing = indexer.existing(source)
            for item in listed:
                held = existing.get(item.key)
                if item.text is None and (held is None or held[0] != item.hash):
                    raise Conflict(f"{item.path}: the server lacks the section of hash {item.hash[:12]}, and its "
                                   "text was not sent — read its list again")
            task = Task(uuid.uuid4().hex, "push", source=source.id)
            self.busy[key] = task.id

        def work(task: Task) -> None:
            try:
                with self.writing:
                    report = indexer.apply(source, listed, self._progress(task))
                task.reports.append(asdict(report))
                self._record(source, commit)        # once the task ends, and only then
            finally:
                with self.lock:
                    self.busy.pop(key, None)
        return self._start(task, work)

    def drop_source(self, source_id: str) -> dict:
        """Every point of a source, in every collection, and what is recorded of it."""
        if not source_id:
            raise Refused("`--drop-source` names a source")
        with self.writing, self.lock:
            if any(k[0] == source_id for k in self.busy):
                raise Conflict(f"{source_id}: a push of it is running; try again once it ended")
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
                    entry["sources"] = [s for s in entry.get("sources", []) if s.get("id") != source_id]
            write_json(self.state_file, data)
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
