"""Several models side by side (ADR-016 §9, 2026-12-29, phase 3): each in a process of its own, with a store
of its own, loaded when a call names it and let go once unused; and an index of 1.11, moved with nothing
embedded again."""

import contextlib
import dataclasses
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import HTTPServer
from pathlib import Path
from unittest import mock

from support import alive, command, environ, requires_service, stop, wait_until, write
from test_background import RULES, guide, ticking
from test_change_of_model import FIRST, SECOND, Listening

from cortex_core.vectors import Filter, Match, VectorStoreError
from cortex_memory import cli, engine as engine_module, folders
from cortex_memory.embedders import EmbedderError
from cortex_memory.engine import Engine, Loading, Refused
from cortex_memory.folders import ABOUT, OLD, Folders
from cortex_memory.indexer import Indexer
from cortex_memory.models import stand_in
from cortex_memory.settings import ModelSettings, SettingsError, load, model_of, source_models
from cortex_memory.sources import Source, Tree
from cortex_memory.testing import HashEmbedder, HashSparseEncoder
from cortex_memory.worker import Worker, build

SMALL, LARGE = {"embedder": "testing", "window": 64}, {"embedder": "testing", "window": 128}


class FolderCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)


class WorkerTest(unittest.TestCase):
    def worker(self, window=64, **extra) -> Worker:
        with mock.patch.dict(os.environ, extra):
            worker = Worker(ModelSettings("testing", "", window), "bm25-fr", "")
        self.addCleanup(worker.close)
        return worker

    def test_it_answers_as_the_model_does_in_this_process(self):
        worker, (embedder, sparse) = self.worker(), build(ModelSettings("testing", "", 64), "bm25-fr", "")
        texts = ["Two people review a change.", "une équipe — ✓", ""]       # english-check:ignore — a text of another language
        self.assertEqual((worker.model_id, worker.dimension), (embedder.model_id, embedder.dimension))
        self.assertEqual(worker.embed_documents(texts), embedder.embed_documents(texts))
        self.assertEqual(worker.embed_query(texts[0]), embedder.embed_query(texts[0]))
        self.assertEqual(worker.sparse.encode_documents(texts), sparse.encode_documents(texts))
        self.assertEqual(worker.sparse.encode_query(texts[0]), sparse.encode_query(texts[0]))
        section = (("Guide", "Part"), "word " * 200)
        self.assertEqual(worker.cut(*section), Indexer(mock.Mock(capabilities=()), embedder).cut(*section))
        self.assertGreater(worker.resident(), 1_000_000)

    def test_a_question_is_embedded_while_a_batch_is(self):
        worker = self.worker(CORTEX_MEMORY_TESTING_DELAY="2")
        batch = threading.Thread(target=worker.embed_documents, args=(["a"],))
        batch.start()
        began = time.monotonic()
        worker.embed_query("b")
        self.assertLess(time.monotonic() - began, 1)
        self.assertTrue(batch.is_alive())
        batch.join()

    def test_one_that_does_not_load_says_why_and_leaves_no_process(self):
        with self.assertRaisesRegex(EmbedderError, "nowhere is not one of the local models"):
            Worker(ModelSettings("local", "nowhere", 0), "off", "")

    def test_one_killed_while_it_answers_leaves_nobody_waiting(self):
        cut = ("import json, sys, time\nsys.stdin.readline()\n"
               "print(json.dumps([0, {'model_id': 'm', 'dimension': 2, 'sparse': False}, None]), flush=True)\n"
               "sys.stdin.readline()\nprint('[1, [[0.25, 0.', end='', flush=True)\n%s")
        for name, end in (("killed", "import os; os._exit(9)"), ("no answer at all", "print('?', flush=True); time.sleep(60)")):
            with self.subTest(name), mock.patch.object(
                    subprocess, "Popen", lambda _, **given: real([sys.executable, "-c", cut % end], **given)):
                worker = self.worker()
                asked = worker._send(("embed_documents", ["a"]))
                with self.assertRaisesRegex(EmbedderError, "process ended"):
                    asked.result(timeout=20)
                self.assertFalse(worker.alive, "the next call starts another")

    def test_its_process_shows_no_key_and_no_token(self):
        given = ModelSettings("openai-compatible", "m", 512, "http://127.0.0.1:9", key="sk-SECRET")
        started = []
        with mock.patch.dict(os.environ, {"CORTEX_MEMORY_TOKEN": "token-SECRET", "CORTEX_MEMORY_INDEX_TOKEN_FILE": "SECRET",
                                          "OURS": "sk-SECRET\n"}), \
                mock.patch.object(subprocess, "Popen", side_effect=lambda *a, **k: started.append((a, k)) or real(*a, **k)) as _, \
                self.assertRaises(EmbedderError) as failed:
            Worker(given, "off", "")
        ((arguments, options),) = started
        self.assertNotIn("SECRET", f"{arguments} {options['env']}")
        self.assertNotIn("SECRET", f"{failed.exception} {given!r}")

    def test_what_builds_the_image_and_what_checks_it_load_a_model(self):
        root = Path(__file__).resolve().parents[2]
        for path in ("memory/Dockerfile", ".github/workflows/memory-tests.yml"):
            code, = re.findall(r'"(from cortex_memory\.engine import build_embedder; [^"]+)"', (root / path).read_text(encoding="utf-8"))
            with self.subTest(path), tempfile.TemporaryDirectory() as home:
                done = subprocess.run([sys.executable, "-c", code], env=environ(Path(home)), capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, done.stderr), (0, ""))

    @unittest.skipIf(os.name == "nt", "Windows has no such signal")
    def test_it_ends_with_the_service_even_killed(self):
        script = ("import time\nfrom cortex_memory.settings import ModelSettings\nfrom cortex_memory.worker import Worker\n"
                  "print(Worker(ModelSettings('testing', '', 64), 'off', '')._process.pid, flush=True)\ntime.sleep(60)")
        service = subprocess.Popen([sys.executable, "-c", script], env=environ(Path(tempfile.gettempdir())),
                                   stdout=subprocess.PIPE, text=True)
        self.addCleanup(service.stdout.close)
        worker = int(service.stdout.readline())
        self.assertTrue(alive(worker))
        service.send_signal(signal.SIGKILL)
        service.wait()
        wait_until(lambda: not alive(worker) or ended(worker), timeout=10)


real, built = subprocess.Popen, engine_module.build_embedder


def ended(pid: int) -> bool:
    """A child whose parent is gone, that nothing waits for in a container."""
    try:
        return Path(f"/proc/{pid}/stat").read_text(encoding="ascii").split(")")[1].split()[0] == "Z"
    except OSError:
        return True


@requires_service
class FoldersTest(FolderCase):
    def filled(self, store, window: int, files: dict, name="one", sparse=True) -> Indexer:
        indexer = Indexer(store, HashEmbedder(window=window), HashSparseEncoder() if sparse else None)
        indexer.index(Source(name, "local", "", ""), Tree(files, lambda path, *_: files[path].encode()))
        return indexer

    def points(self, store, collection):
        """Each point whole; a direction is written again, so to a rounding."""
        return {p.id: ([round(x, 6) + 0.0 for x in p.dense], p.sparse, p.payload) for p in store.read(collection)}

    def test_a_closed_store_says_what_it_holds_and_opens_when_it_is_called(self):
        store = Folders(self.base)
        self.addCleanup(store.close)
        first, second = self.filled(store, 64, RULES), self.filled(store, 128, guide(3))
        store.rest(60)
        self.assertEqual(len([f for f in store._folders.values() if f.store]), 2, "used a moment ago")
        store.rest(0)
        with mock.patch("cortex_memory.qdrant_store.QdrantVectorStore", side_effect=AssertionError("opened")):
            self.assertEqual([(info.model_id, info.points) for info in store.collections()], [(FIRST, 3), (SECOND, 2)])
        self.assertEqual(store.count(first.collection, Filter((Match("class", "docs"),))), 2)
        self.assertEqual([bool(f.store) for f in store._folders.values()], [True, False], "that one alone")
        killed = Folders(self.base)                             # what a service that was killed leaves
        store.delete(first.collection, where=Filter((Match("class", "docs"),)))
        store._folders[first.collection].store.close()
        store._folders.clear()
        self.addCleanup(killed.close)
        self.assertEqual({info.name: info.points for info in killed.collections()}, {first.collection: 0, second.collection: 3})
        killed.drop_collection(first.collection)
        self.assertEqual([info.name for info in killed.collections()], [second.collection])

    def test_a_removal_cut_short_leaves_no_half_of_a_collection(self):
        store = Folders(self.base)
        self.addCleanup(store.close)
        first, second = self.filled(store, 64, RULES), self.filled(store, 128, guide(3))
        with mock.patch.object(shutil, "rmtree") as held:           # a file that another program holds, on Windows
            store.drop_collection(first.collection)
        self.assertEqual(held.call_count, 1)
        self.assertEqual([info.name for info in store.collections()], [second.collection])
        store.close()
        again = Folders(self.base)
        self.addCleanup(again.close)
        again.prepare()
        self.assertEqual([path.name for path in self.base.iterdir()], [again.path(second.collection).name])
        again.close()
        shutil.rmtree(again.path(second.collection) / "qdrant")     # by hand
        again.prepare()
        self.assertEqual(again.collections(), [])
        self.assertEqual(self.filled(again, 128, guide(3)).collection, second.collection, "made again")
        self.assertEqual(again.count(second.collection), 3)

    def old(self):
        """1.11's one folder, with two collections."""
        from cortex_memory.qdrant_store import QdrantVectorStore
        store = QdrantVectorStore(path=str(self.base / OLD))
        found = {}
        for window, files in ((64, RULES), (128, guide(5))):
            collection = self.filled(store, window, files).collection
            found[collection] = self.points(store, collection)
        store.close()
        return found

    def test_an_index_of_1_11_is_copied_whole_each_model_in_its_folder(self):
        before = self.old()
        store = Folders(self.base)
        self.addCleanup(store.close)
        store.prepare()
        self.assertFalse((self.base / OLD).exists())
        self.assertEqual({name: self.points(store, name) for name in before}, before)
        store.prepare()
        self.assertEqual(len(store.collections()), 2, "done once")

    def test_the_folder_of_1_11_stays_until_every_copy_is_whole_and_opens(self):
        from cortex_memory.qdrant_store import QdrantVectorStore
        before, store = self.old(), Folders(self.base)
        self.addCleanup(store.close)
        for target, name, wrong, why in ((QdrantVectorStore, "upsert", lambda *_: None, "does not hold its"),
                                         (Folders, "count", mock.Mock(side_effect=OSError("no copy opens")), "no copy opens")):
            with self.subTest(name), mock.patch.object(target, name, wrong), self.assertRaisesRegex(Exception, why):
                store.prepare()
            self.assertTrue((self.base / OLD).is_dir())
        store.prepare()
        self.assertEqual({name: self.points(store, name) for name in before}, before)

    def test_no_call_of_another_thread_comes_between_those_made_together(self):
        store = Folders(self.base)
        self.addCleanup(store.close)
        name, counted = self.filled(store, 64, RULES).collection, []
        other = threading.Thread(target=lambda: counted.append(store.count(name)))
        with store.together(name):
            other.start()
            other.join(0.5)
            self.assertEqual(counted, [])
            store.delete(name, where=Filter((Match("class", "docs"),)))
        other.join(10)
        self.assertEqual(counted, [0])

    def back_to_1_11(self, sparse=True, copied=True):
        """Two sources copied, then 1.11 run again: it wrote one, stopped in the middle of the other."""
        from cortex_memory.qdrant_store import QdrantVectorStore
        store = Folders(self.base)
        self.addCleanup(store.close)
        self.filled(store, 64, guide(4), name="kept", sparse=copied)
        self.filled(store, 64, {"docs/a.md": "# A\n\nA text dropped since.\n"}, name="dropped", sparse=copied)
        collection = self.filled(store, 64, RULES, name="pushed", sparse=copied).collection
        old = QdrantVectorStore(path=str(self.base / OLD))
        for name, files in (("pushed", {"docs/rules.md": "# Reviews\n\nThree people review a change.\n"}), ("kept", guide(1))):
            Indexer(old, HashEmbedder(window=64), HashSparseEncoder() if sparse else None).index(
                Source(name, "local", "", ""), Tree(files, lambda path, *_: files[path].encode()))
        old.close()
        return store, collection

    def texts(self, store, collection):
        found = {}
        for point in store.read(collection):
            found.setdefault(point.payload["source"], []).append(point.payload["text"])
        return {name: len(texts) if name == "kept" else texts for name, texts in found.items()}

    def test_after_a_way_back_a_server_takes_what_1_11_recorded_and_that_alone(self):
        store, collection = self.back_to_1_11()
        records, told = {collection: {("kept", ""): False, ("pushed", ""): True}}, []
        with mock.patch.object(Folders, "upsert", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            store.prepare(records, lost=told.append)                 # cut short: taken again
        store.prepare(records, lost=told.append, moved=lambda: told.append((self.base / OLD).exists()))
        self.assertEqual(told, [True], "told before the folder goes")
        self.assertFalse((self.base / OLD).exists())
        self.assertEqual(self.texts(store, collection), {"kept": 4, "pushed": ["Three people review a change."]})

    def test_of_two_kinds_of_collection_the_one_now_set_is_kept(self):
        # ``copied``: of the copy, as before 1.11 ran again with the other; ``sparse``: as set now.
        for copied, sparse, written, lost, texts in (
                (True, True, True, "pushed", {"kept": 4}), (True, False, True, "kept", {"pushed": 1}),
                (True, False, False, None, {"kept": 4, "pushed": 2}), (False, False, True, "pushed", {"kept": 4}),
                (False, True, True, "kept", {"pushed": 1})):
            with self.subTest(copied=copied, sparse=sparse, written=written):
                store, collection = self.back_to_1_11(sparse=not copied, copied=copied)
                told, remove = [], shutil.rmtree
                with mock.patch.object(shutil, "rmtree", side_effect=lambda path, **kwargs: told.append(path.name) or remove(path, **kwargs)):
                    store.prepare({collection: {("kept", ""): False, ("pushed", ""): written}}, sparse=sparse,
                                  lost=lambda sources: told.append(sources))
                self.assertEqual({name[0] for name in told if isinstance(name, str)}, {"."}, "none is removed in its place")
                told = [sources for sources in told if not isinstance(sources, str)]
                self.assertEqual(told, [{(collection, lost)}] if lost else [])
                found = self.texts(store, collection)
                self.assertEqual({name: found[name] if name == "kept" else len(found[name]) for name in found}, texts)
                self.assertEqual([info.sparse for info in store.collections()], [sparse if written else copied])
                store.close()
                shutil.rmtree(self.base)

    def test_an_update_with_hybrid_search_changed_loses_nothing(self):
        before, told = self.old(), []
        store = Folders(self.base)
        self.addCleanup(store.close)
        store.prepare({name: {("one", ""): True} for name in before}, sparse=False, lost=told.append)
        self.assertEqual((told, {name: self.points(store, name) for name in before}), ([], before))

    def test_after_a_way_back_a_source_is_taken_whole_whatever_its_length(self):
        from cortex_memory.qdrant_store import QdrantVectorStore
        store = Folders(self.base)
        self.addCleanup(store.close)
        collection = self.filled(store, 64, guide(1)).collection
        old = QdrantVectorStore(path=str(self.base / OLD))
        self.filled(old, 64, guide(5))
        old.close()
        with mock.patch.object(folders, "BATCH", 2):
            store.prepare({collection: {("one", ""): True}})
        self.assertEqual(store.count(collection), 5)

    def test_after_a_way_back_a_machine_keeps_its_copy_and_reads_again(self):
        store, collection = self.back_to_1_11()
        store.prepare()
        self.assertFalse((self.base / OLD).exists())
        self.assertEqual({name: len(texts) if name != "kept" else texts for name, texts in self.texts(store, collection).items()},
                         {"kept": 4, "dropped": 1, "pushed": 2})

    def test_a_copy_cut_short_loses_nothing(self):
        before = self.old()
        saved = self.base.with_name(self.base.name + "-saved")
        shutil.copytree(self.base, saved)
        self.addCleanup(shutil.rmtree, saved)
        from cortex_memory.qdrant_store import QdrantVectorStore
        steps = [(QdrantVectorStore, "upsert"), (QdrantVectorStore, "ensure_collection"), (os, "replace"), (shutil, "rmtree")]
        cuts = 0
        for target, name in steps:
            for nth in range(1, 9):
                shutil.rmtree(self.base)
                shutil.copytree(saved, self.base)
                kept, calls = getattr(target, name), []

                def cut(*args, **kwargs):
                    calls.append(args)
                    if len(calls) == nth:
                        raise KeyboardInterrupt
                    return kept(*args, **kwargs)
                store = Folders(self.base)
                with self.subTest(step=name, nth=nth):
                    try:
                        with mock.patch.object(target, name, cut), mock.patch.object(folders, "BATCH", 2):
                            store.prepare()
                    except KeyboardInterrupt:
                        cuts += 1
                    store.close()
                    again = Folders(self.base)
                    again.prepare()
                    self.assertEqual({at: self.points(again, at) for at in before}, before)
                    self.assertEqual(sorted(p.name for p in self.base.iterdir()), sorted(again.path(at).name for at in before))
                    again.close()
                if len(calls) < nth:
                    break
        self.assertGreater(cuts, 8)


@requires_service
class EngineTest(FolderCase):
    """The engine as the service runs it: a store a model, and each model in its process."""

    def setUp(self):
        super().setUp()
        patched = mock.patch.object(engine_module, "now", ticking())
        patched.start()
        self.addCleanup(patched.stop)

    def engine(self, server=False, **extra) -> Engine:
        engine = Engine(load({"CORTEX_MEMORY_HOME": str(self.base / "home"), "CORTEX_MEMORY_TESTING": "1",
                              "CORTEX_MEMORY_EMBEDDER": "testing", **extra}), server=server)
        engine.open()
        self.addCleanup(engine.close)
        self.addCleanup(lambda: wait_until(lambda: not engine.working))
        return engine

    def source(self, name, files):
        write(self.base / name, files)
        return {"id": name, "kind": "local", "root": str(self.base / name), "ref": f"local:{name}"}

    def found(self, engine, source, model, query="a merge is a release"):
        answer = engine.search(query, [source], limit=50, model=model)
        self.assertEqual(answer["indexing"], [])
        return {hit["model"] for hit in answer["hits"]}, [hit["text"] for hit in answer["hits"]]

    def test_an_index_of_1_11_is_served_with_nothing_embedded_again(self):
        from cortex_memory.qdrant_store import QdrantVectorStore
        rules = self.source("rules", RULES)
        old = QdrantVectorStore(path=str(self.base / "home/index" / OLD))
        given = Source("rules", "local", "", rules["ref"])
        Indexer(old, HashEmbedder(), HashSparseEncoder()).index(given, Tree(RULES, lambda path, *_: RULES[path].encode()))
        old.close()
        engine = self.engine()
        with mock.patch.object(Worker, "embed_documents", side_effect=AssertionError("embedded again")):
            models, texts = self.found(engine, rules, None)
        self.assertEqual((models, len(texts)), ({FIRST}, 2))
        self.assertFalse((self.base / "home/index" / OLD).exists())

    def pushed(self, engine, name, text, commit):
        given = {"path": "docs/a.md", "heading": ["A"], "occurrence": 0, "cls": "docs", "hash": text, "text": text}
        task = engine.push({"source": {"id": name, "kind": "git", "ref": "main"}, "commit": commit, "sections": [given],
                            "expected": engine.sections(name)["commit"]})
        wait_until(lambda: task.state != "running", step=0.02)
        self.assertEqual(task.state, "done", task.error)

    def test_hybrid_search_changed_on_the_way_back_loses_no_text_in_silence(self):
        from cortex_memory.qdrant_store import QdrantVectorStore
        home, saved, sources = self.base / "home", self.base / "saved", [{"id": "one"}, {"id": "two"}]
        engine = self.engine(server=True)
        self.pushed(engine, "one", "First text of one.", "c1")
        self.pushed(engine, "two", "First text of two.", "c1")
        engine.close()
        old = QdrantVectorStore(path=str(home / "index" / OLD))                       # 1.11, with hybrid search off
        files = {"docs/a.md": "# A\n\nSecond text of two.\n"}
        Indexer(old, HashEmbedder()).index(Source("two", "git", "", "main"), Tree(files, lambda path, *_: files[path].encode()))
        old.close()
        data = json.loads(engine.state_file.read_text())
        for rows in data.values():
            del rows["two"]["at"]
            rows["two"]["commit"] = "c2"
        engine.state_file.write_text(json.dumps(data))
        os.replace(home, saved)
        for sparse, answers, lost in (("off", ("two", "Second text of two."), "one"), ("bm25-fr", ("one", "First text of one."), "two")):
            for nth in range(1, 20):                                                   # cut before each rename, then not
                shutil.rmtree(home, ignore_errors=True)
                shutil.copytree(saved, home)
                replace, calls = os.replace, []

                def cut(*args):
                    calls.append(args)
                    if len(calls) == nth:
                        raise KeyboardInterrupt
                    replace(*args)
                engine = self.engine(server=True, CORTEX_MEMORY_SPARSE=sparse)
                with mock.patch.object(os, "replace", cut), contextlib.suppress(KeyboardInterrupt):
                    engine._prepare()
                engine.store.close()
                engine = self.engine(server=True, CORTEX_MEMORY_SPARSE=sparse)
                engine._prepare()
                with self.subTest(sparse=sparse, nth=nth):
                    self.assertEqual({row["id"]: (bool(row["model"]), row["docs"], row["error"]) for row in engine.status()["sources"]},
                                     {answers[0]: (True, 1, ""), lost: (False, 0, engine_module.LOST)})
                if len(calls) < nth:
                    break
                engine.close()
            self.assertGreater(nth, 3)
            answer = engine.search("a text", sources)
            self.assertEqual([(hit["source"], hit["text"]) for hit in answer["hits"]], [answers])
            self.assertEqual([(row["id"], row["answers"], row["error"]) for row in answer["indexing"]], [(lost, False, engine_module.LOST)])
            self.assertEqual(engine.sections(lost)["held"], False)
            reading = engine_module.Reading(Source(lost, "git", "", "main"), engine.default)
            with mock.patch.dict(engine.readings, {reading.key: reading}):            # its push runs
                self.assertEqual([(row["id"], row["error"]) for row in engine.search("a text", sources)["indexing"]], [(lost, "")])
            self.pushed(engine, lost, "Third text.", "c3")
            answer = engine.search("a text", sources)
            self.assertEqual(({hit["source"] for hit in answer["hits"]}, answer["indexing"]), ({"one", "two"}, []))
            self.assertEqual({row["error"] for row in engine.status()["sources"]}, {""})
            engine.close()

    def test_an_index_being_copied_is_said_and_one_that_does_not_open_too(self):
        rules, engine, copied = self.source("rules", RULES), self.engine(), threading.Event()
        (self.base / "home/index" / OLD).mkdir()
        self.addCleanup(copied.set)

        def copy(store, *_):
            copied.wait(20)
            raise OSError("no space left")
        with mock.patch.object(Folders, "prepare", copy), mock.patch.object(engine_module, "MODEL_WAIT", 0.2):
            for ask in (lambda: engine.search("x", [rules]), engine.drop_stale, lambda: engine.drop_source("rules")):
                with self.assertRaisesRegex(Loading, "being copied.*ask again"):
                    ask()
            self.assertEqual(engine.status([rules])["warnings"], [engine_module.COPYING])
            copied.set()
            wait_until(lambda: engine.broken)
            with self.assertRaisesRegex(VectorStoreError, "no space left"):
                engine.search("x", [rules])
            self.assertIn("no space left", engine.status()["warnings"][0])
        engine.default._again = 0.0
        self.assertEqual(self.found(engine, rules, None)[0], {FIRST}, "tried again once there is room")

    def test_a_model_loads_when_a_call_names_it_and_leaves_once_unused_with_its_store(self):
        rules, engine = self.source("rules", RULES), self.engine()
        self.assertEqual(engine.status()["model_state"], "not in memory")
        self.assertEqual(engine.status(model=SMALL)["models"], [], "a status loads nothing")
        for model, name in ((SMALL, SECOND), (LARGE, FIRST), (None, FIRST), (SMALL, SECOND)):
            self.assertEqual(self.found(engine, rules, model)[0], {name})
        rows = engine.status()["models"]
        self.assertEqual({(row["model"], row["state"]) for row in rows}, {(FIRST, "ready"), (SECOND, "ready")})
        self.assertTrue(all(row["resident"] > 1_000_000 for row in rows))
        processes = [model._indexer.embedder._process for model in engine.models.values()]
        engine.rest(60)
        self.assertEqual(len(engine.status()["models"]), 2, "used a moment ago")
        small = engine._entry(stand_in(SECOND, testing=True))
        small.used -= 100
        engine.status()
        engine.rest(60)
        self.assertEqual([row["model"] for row in engine.status()["models"]], [FIRST], "a status is no use of it")
        self.found(engine, rules, SMALL)
        processes += [model._indexer.embedder._process for model in engine.models.values()]
        with engine.default.using():
            engine.rest(0)
            self.assertEqual([row["model"] for row in engine.status()["models"]], [FIRST], "one in use stays")
        engine.rest(0)
        self.assertEqual((engine.status()["models"], list(engine.models)), ([], [engine.default.wanted]))
        self.assertTrue(all(process.poll() is not None for process in processes))
        engine.rest(0)
        self.assertEqual([folder.store for folder in engine.store._folders.values()], [None, None])
        self.assertEqual(self.found(engine, rules, SMALL)[0], {SECOND}, "and loads again")

    def test_a_model_let_go_as_a_call_takes_it_leaves_again(self):
        engine = self.engine()
        taken = engine._entry(stand_in(SECOND, testing=True))
        engine.rest(0)
        self.assertNotIn(taken, engine.models.values())
        with engine.ready(taken) as indexer:
            process = indexer.embedder._process
        engine.rest(0)
        self.assertIsNotNone(process.poll())
        self.assertEqual(list(engine.models), [engine.default.wanted])

    def test_two_calls_that_take_a_model_as_it_is_let_go_leave_no_process(self):
        engine = self.engine()
        one = engine._entry(stand_in(SECOND, testing=True))
        engine.rest(0)
        other = engine._entry(one.wanted)
        self.assertIsNot(one, other)
        for model in (other, one):
            model.start().wait()
        processes = [model._indexer.embedder._process for model in (one, other)]
        engine.rest(0)
        self.assertTrue(all(process.poll() is not None for process in processes))
        self.assertFalse(engine.apart)

    def test_a_model_called_as_its_process_ends_is_not_forgotten(self):
        rules, engine = self.source("rules", RULES), self.engine()
        self.found(engine, rules, SMALL)
        close = Worker.close

        def called(worker):
            close(worker)
            with mock.patch.object(Worker, "close", close):
                self.found(engine, rules, SMALL)
        with mock.patch.object(Worker, "close", called):
            engine.rest(0)
        self.assertIn(SECOND, [row["model"] for row in engine.status()["models"]])
        self.assertEqual(self.found(engine, rules, SMALL)[0], {SECOND})
        process = engine._entry(stand_in(SECOND, testing=True))._indexer.embedder._process
        engine.rest(0)
        self.assertIsNotNone(process.poll())

    def test_a_model_whose_process_died_starts_again(self):
        rules, engine = self.source("rules", RULES), self.engine()
        self.found(engine, rules, None)
        engine.default._indexer.embedder._process.kill()
        engine.default._indexer.embedder._process.wait()
        self.assertEqual(self.found(engine, rules, None)[0], {FIRST})
        worker = engine.default._indexer.embedder
        with mock.patch.dict(os.environ, {"CORTEX_MEMORY_TESTING_DELAY": "20"}):
            slow = engine._entry(ModelSettings("testing", "", 32))
            with engine.ready(slow) as indexer:
                threading.Timer(0.5, indexer.embedder._process.kill).start()
                with self.assertRaisesRegex(EmbedderError, "process ended"):
                    indexer.embedder.embed_documents(["a batch it dies in"])
        self.assertTrue(worker.alive, "the other is none the worse")

    def test_one_that_failed_is_tried_again(self):
        rules, engine = self.source("rules", RULES), self.engine()
        with mock.patch("cortex_memory.models.RETRY", 0.5):
            with mock.patch.object(engine_module, "build_embedder", side_effect=EmbedderError("no network")) as built:
                for _ in range(2):
                    with self.assertRaisesRegex(EmbedderError, "no network"):
                        self.found(engine, rules, None)
                self.assertEqual(built.call_count, 1, "not at once")
            time.sleep(0.6)
            self.assertEqual(self.found(engine, rules, None)[0], {FIRST})

    def test_status_says_why_a_source_does_not_answer_once_its_model_rests_too(self):
        rules, engine = self.source("rules", RULES), self.engine()
        self.found(engine, rules, None)
        engine.rest(0)
        with mock.patch.object(engine_module, "build_embedder", side_effect=EmbedderError("no network")), \
                self.assertRaisesRegex(EmbedderError, "no network"):
            self.found(engine, rules, None)
        engine.rest(0)
        data, said = engine.status([rules]), io.StringIO()
        self.assertIn("no network", data["model_state"])
        with mock.patch.multiple(cli, connect=lambda _: mock.Mock(request=lambda *_, **__: data), _sources=lambda *_: []), \
                contextlib.redirect_stdout(said):
            cli.cmd_status(engine.settings, mock.Mock(json=False))
        self.assertIn("does not answer: its model", said.getvalue())
        self.assertNotIn("change of model", said.getvalue())

    def test_status_says_so_of_a_model_that_is_not_the_service_s_and_keeps_no_key(self):
        rules, engine = self.source("rules", RULES), self.engine()
        self.found(engine, rules, SMALL)
        engine.rest(0)
        with mock.patch.object(engine_module, "build_embedder", side_effect=EmbedderError("no network")):
            with self.assertRaisesRegex(EmbedderError, "no network"):
                self.found(engine, rules, SMALL)
            keyed = engine._entry(dataclasses.replace(stand_in(SECOND, testing=True), window=8, key="sk-SECRET")).start()
            keyed.wait()
        engine.source_models = {"other": keyed.wanted}              # a server's file names it: it holds the key anyway
        engine.rest(0)
        self.assertIn(keyed.wanted, engine.models)
        engine.source_models = {}
        engine.rest(0)
        self.assertIn("no network", engine.status([rules], model=SMALL)["sources"][0]["error"])
        warned, = engine.status([rules])["warnings"]
        self.assertTrue(warned.startswith(f"{SECOND} did not load, and its sources do not answer"), warned)
        with mock.patch.object(engine_module, "build_embedder", side_effect=EmbedderError("no such model")), \
                self.assertRaisesRegex(EmbedderError, "no such model"):
            engine.search("x", [rules], model={"embedder": "testing", "window": 32})
        self.assertEqual(engine.status([rules])["warnings"], [warned], "none of a model that no source waits for")
        engine.store.rest(0)
        engine.status([self.source("never", RULES)])
        self.assertEqual([folder.path.name for folder in engine.store._folders.values() if folder.store], [], "none is opened")
        self.assertNotIn("SECRET", "".join(wanted.key for wanted in engine.models))

    def test_status_says_so_of_a_previous_model_too(self):
        rules, engine = self.source("rules", RULES), self.engine()
        self.found(engine, rules, None)
        engine.rest(0)

        def built_or_not(model, settings):
            if model == engine.default.wanted:
                raise EmbedderError("no network")
            return built(model, settings)
        with mock.patch.object(engine_module, "build_embedder", built_or_not):
            engine._entry(engine.default.wanted).start().wait()
        row = engine.status([rules], model=SMALL)["sources"][0]
        self.assertEqual((row["model"], row["wanted"]), ("", SECOND))
        self.assertIn(f"its model {FIRST} failed to load", row["error"])

    def test_one_whose_collection_does_not_open_leaves_no_process(self):
        rules, engine, started = self.source("rules", RULES), self.engine(), []
        with mock.patch.object(Indexer, "ensure", side_effect=OSError("no space left")), \
                mock.patch.object(engine_module, "build_embedder", side_effect=lambda *given: started.append(built(*given)) or started[-1]), \
                self.assertRaisesRegex(EmbedderError, "no space left"):
            self.found(engine, rules, None)
        self.assertIsNotNone(started[0][0]._process.poll())

    def test_two_models_read_one_source_side_by_side(self):
        engine, slow = self.engine(), self.source("slow", guide(30))
        tasks = [engine.index_local(str(self.base), [slow], model=model) for model in (SMALL, LARGE)]
        wait_until(lambda: all(task.state != "running" for task in tasks))
        self.assertEqual([(task.state, task.error, task.reports[0]["added"]) for task in tasks], [("done", "", 30)] * 2)
        self.assertEqual({info.points for info in engine.store.collections()}, {30})

    def test_drop_stale_keeps_what_another_project_searches(self):
        engine, one, two = self.engine(), self.source("one", RULES), self.source("two", RULES)
        self.found(engine, one, LARGE)
        self.found(engine, two, SMALL)
        other = {"embedder": "testing", "window": 32}
        self.found(engine, one, other)
        self.found(engine, one, LARGE)                        # it reads nothing: less than 30 seconds after
        self.assertEqual(engine.drop_stale(model=LARGE), {"checkouts": [], "sources": [], "collections": []})
        engine.refreshed = {}
        self.found(engine, one, LARGE)
        self.assertEqual(engine.drop_stale(model=LARGE)["collections"], ["cortex_documents__test_hashed_trigrams_64_w32"])
        self.assertEqual(self.found(engine, two, SMALL)[0], {SECOND})
        shutil.rmtree(self.base / "two")
        self.assertEqual(engine.drop_stale(model=LARGE)["collections"], ["cortex_documents__test_hashed_trigrams_64_w64"])
        self.assertEqual([info.model_id for info in engine.store.collections()], [FIRST])

    def test_drop_stale_keeps_what_was_not_read_again_since_1_11(self):
        engine, one, two = self.engine(), self.source("one", RULES), self.source("two", RULES)
        for source, model in ((one, LARGE), (two, SMALL)):
            task = engine.index_local(source["root"], [source], model=model)
            wait_until(lambda: task.state == "done")
        (self.base / "home/whole.json").unlink()                # 1.11 wrote none
        engine.refreshed = {}
        self.found(engine, one, LARGE)
        self.assertEqual(engine.status(model=LARGE)["warnings"], [], "and none is said to be stale")
        self.assertEqual(engine.drop_stale(model=LARGE)["collections"], [])
        shutil.rmtree(self.base / "two")
        self.assertEqual(engine.drop_stale(model=LARGE)["collections"], ["cortex_documents__test_hashed_trigrams_64_w64"])

    def test_a_model_that_a_call_misnames_is_refused_without_its_key(self):
        rules, engine = self.source("rules", RULES), self.engine()
        external = {"embedder": "openai-compatible", "url": "https://e.example.test", "model": "m", "key": "sk-SECRET"}
        for wrong in ("SECRET", {"embedder": "other"}, {"window": "64"}, {"window": -1}, {"window": True}, {"other": "SECRET"},
                      {**external, "url": ""}, {**external, "url": "https://u:SECRET@e"}, {**external, "key": "sk-SECRET\nx"},
                      {**external, "timeout": -1}, {**external, "key": ["SECRET"]}):
            with self.subTest(wrong=wrong), self.assertRaises(Refused) as refused:
                engine.search("x", [rules], model=wrong)
            self.assertNotIn("SECRET", str(refused.exception))

    def test_a_server_that_1_11_ran_again_serves_each_source_at_the_commit_it_says(self):
        from cortex_memory.qdrant_store import QdrantVectorStore
        path = self.base / "home/state.json"

        def push(name, commit, text, engine):
            held = engine.sections(name)
            task = engine.push({"source": {"id": name, "kind": "git", "ref": "main"}, "commit": commit, "expected": held["commit"],
                                "sections": [{"path": "docs/a.md", "heading": ["A"], "occurrence": 0, "cls": "docs", "hash": commit, "text": text}]})
            wait_until(lambda: task.state != "running")
            self.assertEqual(task.state, "done", task.error)

        def as_1_11(*names):
            """What 1.11 records: no ``at``."""
            data = json.loads(path.read_text(encoding="utf-8"))
            for name in names:
                del data[collection][name]["at"]
            write(path.parent, {path.name: json.dumps(data)})
        engine = self.engine(server=True)
        for name in "ab":
            push(name, "c1", f"The first text of {name}.", engine)
        collection = engine.default.collection
        engine.close()
        as_1_11("a", "b")
        shutil.copytree(engine.store.path(collection) / "qdrant", self.base / "home/index" / OLD)
        shutil.rmtree(engine.store.path(collection))
        first = self.engine(server=True)
        first.search("the text", [{"id": "a"}])
        self.assertTrue(all("at" in row for row in json.loads(path.read_text(encoding="utf-8"))[collection].values()))
        first.close()
        old = QdrantVectorStore(path=str(self.base / "home/index" / OLD))
        files = {"docs/a.md": "# A\n\nThe second text of b.\n"}
        Indexer(old, HashEmbedder(), HashSparseEncoder()).index(Source("b", "git", "", "main"), Tree(files, lambda path, *_: files[path].encode()))
        old.close()
        as_1_11("b")
        again = self.engine(server=True)
        hits = again.search("the text", [{"id": "a"}, {"id": "b"}])["hits"]
        self.assertEqual({hit["source"]: hit["text"] for hit in hits}, {"a": "The first text of a.", "b": "The second text of b."})

    def test_a_server_s_file_gives_a_source_its_model(self):
        write(self.base, {"models.toml": '[[model]]\nsources = ["b"]\nembedder = "testing"\nwindow = 64\n'})
        engine = self.engine(server=True, CORTEX_MEMORY_SOURCE_MODELS=str(self.base / "models.toml"))
        for name in "abc":
            text = f"The text of {name} is short."
            body = {"source": {"id": name, "kind": "git", "ref": "main"}, "commit": "c1", "sections": [
                {"path": "docs/a.md", "heading": ["A"], "occurrence": 0, "cls": "docs", "hash": name, "text": text}]}
            task = engine.push(body)
            wait_until(lambda: task.state != "running")
            self.assertEqual(task.state, "done", task.error)
        hits = engine.search("the text", [{"id": name} for name in "abc"])["hits"]
        self.assertEqual({hit["source"]: hit["model"] for hit in hits}, {"a": FIRST, "b": SECOND, "c": FIRST})
        self.assertEqual({hit["source"] for hit in hits[:2]} & {"b"}, {"b"}, "merged by rank")
        self.assertEqual([row["path"] for row in engine.sections("b")["sections"]], ["docs/a.md"])
        data = engine.status()
        self.assertEqual({row["id"]: (row["model"], row["docs"]) for row in data["sources"]},
                         {"a": (FIRST, 1), "b": (SECOND, 1), "c": (FIRST, 1)})
        self.assertEqual((data["warnings"], [row["current"] for row in data["collections"]]), ([], [True, True]))
        with self.assertRaisesRegex(Refused, "a call names none"):
            engine.search("x", [{"id": "a"}], model=SMALL)
        broken = engine._entry(engine.source_models["b"])
        broken.rest(0.0)
        with mock.patch.object(engine_module, "build_embedder", side_effect=EmbedderError("no network")):
            answer = engine.search("the text", [{"id": name} for name in "abc"])
            self.assertEqual({hit["source"] for hit in answer["hits"]}, {"a", "c"}, "it holds back no other")
            self.assertIn("no network", answer["indexing"][0]["error"])
            with self.assertRaisesRegex(EmbedderError, "no network"):
                engine.search("the text", [{"id": "b"}])


class SettingsTest(FolderCase):
    def test_a_key_is_read_from_its_variable_or_from_its_file(self):
        external = {"CORTEX_MEMORY_EMBEDDER": "openai-compatible", "CORTEX_MEMORY_EMBEDDER_URL": "https://e",
                    "CORTEX_MEMORY_EMBEDDER_MODEL": "m"}
        path = self.base / "key"
        path.write_text("sk-file\n", encoding="utf-8")
        given = load({**external, "CORTEX_MEMORY_EMBEDDER_KEY_FILE": str(path)})
        self.assertEqual(model_of(given).key, "sk-file")
        by_name = load({**external, "CORTEX_MEMORY_EMBEDDER_KEY_ENV": "K"})
        self.assertEqual(model_of(by_name, {"K": "sk-variable"}).key, "sk-variable")
        with self.assertRaisesRegex(SettingsError, r"\$K, which is not set"):
            model_of(by_name, {})
        with self.assertRaisesRegex(SettingsError, "keep one"):
            load({"CORTEX_MEMORY_EMBEDDER_KEY_FILE": str(path), "CORTEX_MEMORY_EMBEDDER_KEY_ENV": "K"})
        path.write_text("sk-SECRET\nsk-SECRET\n", encoding="utf-8")
        with self.assertRaises(SettingsError) as refused:
            model_of(given)
        self.assertNotIn("SECRET", str(refused.exception))

    def test_a_server_s_file_of_models(self):
        def read(text, environ={}):                                                    # noqa: B006
            write(self.base, {"models.toml": text})
            return source_models(load({"CORTEX_MEMORY_SOURCE_MODELS": str(self.base / "models.toml")}), environ)
        external = '[[model]]\nsources = ["a", "b"]\nembedder = "openai-compatible"\nurl = "https://e"\nmodel = "m"\n'
        found = read(external + 'key_env = "K"\n[[model]]\nsources = ["c"]\nmodel = "hotchpotch/bekko-embedding-v1-a8m"\n', {"K": "sk"})
        self.assertEqual([(name, model.model, model.window, model.key) for name, model in found.items()],
                         [("a", "m", 512, "sk"), ("b", "m", 512, "sk"), ("c", "hotchpotch/bekko-embedding-v1-a8m", 512, "")])
        write(self.base, {"key": "sk-file"})
        self.assertEqual(read(external + f"key_file = '{self.base / 'key'}'\n")["a"].key, "sk-file")
        for wrong, why in (("[[model]\n", "no TOML"), ("[model]\n", r"\[\[model\]\] table"), ("[[model]]\nmodel = 'x'\n", "`sources`"),
                           (external + 'key = "sk-SECRET"\n', "is not written here"), (external + 'key_env = "K"\n', "not set"),
                           (external + 'key_env = "K"\nkey_file = "x"\n', "not both"), (external + external, "has a model already"),
                           (external + 'other = "x"\n', "not 'other'")):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(SettingsError, why) as refused:
                read(wrong)
            self.assertNotIn("SECRET", str(refused.exception))


@requires_service
class KeyTest(FolderCase):
    """A key that a call gives reaches the endpoint, and is in no file, no log and no answer."""

    def test_it_is_written_nowhere(self):
        self.written_nowhere(False)

    def test_nor_when_the_command_that_starts_the_service_names_it(self):
        self.written_nowhere(True)

    def written_nowhere(self, with_its_key):
        endpoint = HTTPServer(("127.0.0.1", 0), Listening)
        endpoint.received, endpoint.keys = [], []
        threading.Thread(target=endpoint.serve_forever, daemon=True).start()
        self.addCleanup(endpoint.server_close)
        self.addCleanup(endpoint.shutdown)
        home, project = self.base / "home", self.base / "project"
        write(project, {"docs/guide.md": "# Guide\n\nThe service answers by meaning.\n"})
        plain = environ(home, CORTEX_MEMORY_SPARSE="off", CORTEX_MEMORY_TRACE="1", CORTEX_MEMORY_LOG="debug")
        given = dict(plain, CORTEX_MEMORY_EMBEDDER="openai-compatible", CORTEX_MEMORY_EMBEDDER_MODEL="m",
                     CORTEX_MEMORY_EMBEDDER_URL=f"http://127.0.0.1:{endpoint.server_port}/v1", CORTEX_MEMORY_EMBEDDER_KEY_ENV="OURS",
                     OURS="sk-SECRET")

        def run(env, *args):
            done = subprocess.run(command(*args), cwd=project, env=env, capture_output=True, text=True, timeout=120)
            return done.returncode, done.stdout + done.stderr
        said = [run(given if with_its_key else plain, "status")]    # it starts the service, which may never see the variable
        record = (home / "service.json").read_text()
        self.addCleanup(stop, json.loads(record)["pid"])
        said += [run(given, "index"), run(given, "search", "service", "--json"), run(given, "status", "--json")]
        self.assertEqual([code for code, _ in said], [0, 0, 0, 0], said)
        self.assertEqual(set(endpoint.keys), {"Bearer sk-SECRET"})
        self.assertEqual(len(json.loads(said[2][1])["hits"]), 1)
        endpoint.refuses = True
        said.append(run(given, "search", "another question"))
        self.assertEqual(said[-1][0], 1)
        self.assertNotIn("SECRET", "".join(text for _, text in said))
        self.assertNotIn("SECRET", (home / "service.json").read_text())
        stop(json.loads(record)["pid"])                             # Windows lets nobody read what a process holds
        files = [path for path in home.rglob("*") if path.is_file()]
        self.assertTrue(any(path.name == "service.log" for path in files) and any(path.name == ABOUT for path in files))
        self.assertEqual([path for path in files if b"SECRET" in path.read_bytes()], [])


if __name__ == "__main__":
    unittest.main()
