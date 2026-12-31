"""A search does not wait for an index (ADR-016 §9, 2026-12-29, phase 1): what answers while sources are read,
in which order they are, and what an index cut short leaves. The store is the reference one, in memory."""

import itertools
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from support import wait_until, write

from cortex_core.vectors import InMemoryVectorStore
from cortex_memory import engine as engine_module
from cortex_memory.embedders import EmbedderError
from cortex_memory.engine import Engine, Loading
from cortex_memory.indexer import BATCH, FIRST_BATCH, Indexer
from cortex_memory.settings import load
from cortex_memory.sources import Source, Tree
from cortex_memory.testing import HashEmbedder, HashSparseEncoder
from cortex_memory.turns import FIRST_READ, REREAD, Turns

RULES = {"docs/rules.md": "# Reviews\n\nTwo people review a change.\n\n# Releases\n\nA merge is a release.\n"}


def guide(n: int, word: str = "guide") -> dict:
    return {"docs/guide.md": "\n".join(f"# Part {i}\n\nGATED {word} of part {i}.\n" for i in range(n))}


def ticking():
    """The engine's ``now``, each later than the one before: a machine's clock may step back."""
    ticks = itertools.count()
    return lambda *_: f"2026-01-01T00:00:00.{next(ticks):06d}+00:00"


class Gated(HashEmbedder):
    """Embeds a batch that holds GATED once the test lets it: ``allow`` batches, or all when open."""

    def __init__(self):
        super().__init__()
        self.allowed, self.open, self.fails = threading.Semaphore(0), threading.Event(), False
        self.waiting = threading.Event()

    def embed_documents(self, texts):
        if any("GATED" in text for text in texts):
            self.waiting.set()
            while not self.open.is_set() and not self.allowed.acquire(timeout=0.01):
                pass
            if self.fails:
                raise EmbedderError("the endpoint went away")
        return super().embed_documents(texts)


class EngineCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.embedder = Gated()
        self.engine = self.started(self.embedder, "home")
        patched = mock.patch.multiple(engine_module, REFRESH_WAIT=0.5, REFRESH_LEAST=0.5, now=ticking())
        patched.start()
        self.addCleanup(patched.stop)

    def started(self, embedder, home: str, store=None) -> Engine:
        settings = load({"CORTEX_MEMORY_HOME": str(self.base / home), "CORTEX_MEMORY_TESTING": "1",
                         "CORTEX_MEMORY_EMBEDDER": "testing"})
        engine = Engine(settings, server=False)
        with mock.patch.object(engine_module, "build_store", return_value=store or InMemoryVectorStore()), \
                mock.patch.object(engine_module, "build_embedder", return_value=(embedder, HashSparseEncoder())):
            engine.open()
            engine.load()
            with engine.ready():
                pass
        self.addCleanup(self.ended, engine)
        return engine

    def ended(self, engine):
        self.embedder.open.set()
        wait_until(lambda: not engine.working, timeout=20, step=0.01)
        engine.close()

    def source(self, name: str, files: dict) -> dict:
        root = self.base / name
        write(root, files)
        return {"id": name, "kind": "local", "root": str(root), "ref": f"local:{name}", "role": "team"}

    def index(self, *sources, engine=None, **kwargs):
        task = (engine or self.engine).index_local(str(self.base), sources, **kwargs)
        wait_until(lambda: task.state != "running", timeout=20, step=0.01)
        self.assertEqual(task.state, "done", task.error)
        return task

    def search(self, *sources, query="GATED guide of part 3", engine=None):
        """The texts found, and what is being read, by id."""
        answer = (engine or self.engine).search(query, sources, limit=50)
        return [hit["text"] for hit in answer["hits"]], {row["id"]: row for row in answer["indexing"]}

    def again(self, source):
        """The next search reads the source again, as 30 seconds later."""
        self.engine.refreshed.pop((source["id"], source["ref"], self.engine.default.collection), None)


class SearchTest(EngineCase):
    def test_a_first_search_answers_with_the_sources_read_whole_and_says_how_far_the_others_are(self):
        rules, slow = self.source("rules", RULES), self.source("slow", guide(200))
        self.index(rules)
        began = time.monotonic()
        texts, reading = self.search(rules, slow)
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(sorted(texts), ["A merge is a release.", "Two people review a change."])
        self.assertEqual(reading, {"slow": {"id": "slow", "ref": "local:slow", "role": "team", "alias": "",
                                            "model": self.engine.default.id, "answers": False,
                                            "done": 0, "total": 200, "seconds_left": None, "error": ""}})
        self.embedder.allowed.release()
        row = wait_until(lambda: next((r for r in self.engine.status()["indexing"] if r["done"]), None), step=0.01)
        self.assertEqual((row["done"], row["total"]), (BATCH, 200))
        self.assertIsInstance(row["seconds_left"], int)
        texts, reading = self.search(rules, slow)
        self.assertEqual(len(texts), 2, "a source half read answers nothing")
        self.assertFalse(reading["slow"]["answers"])
        self.assertEqual(self.search(rules)[1], {}, "a source the search does not name is not its concern")
        self.embedder.open.set()
        wait_until(lambda: not self.engine.working, step=0.01)
        found, reading = self.search(rules, slow)
        self.assertEqual(reading, {})
        whole = self.started(HashEmbedder(), "other")
        self.index(rules, slow, engine=whole)
        self.assertEqual(found, self.search(rules, slow, engine=whole)[0], "as a finished index")

    def test_with_no_source_ready_there_is_no_hit_and_the_index_is_under_way(self):
        texts, reading = self.search(self.source("slow", guide(40)))
        self.assertEqual((texts, list(reading)), ([], ["slow"]))
        self.assertTrue(self.engine.working, "the service does not stop meanwhile")

    def test_an_edit_is_found_by_the_next_search_while_another_source_is_read(self):
        rules, slow = self.source("rules", RULES), self.source("slow", guide(400))
        self.index(rules)
        self.search(slow)
        self.assertTrue(self.embedder.waiting.wait(10))
        write(self.base / "rules", {"docs/rules.md": RULES["docs/rules.md"].replace("Two", "Three")})
        self.again(rules)
        gate = threading.Thread(target=lambda: [time.sleep(0.05) or self.embedder.allowed.release() for _ in range(4)])
        gate.start()
        with mock.patch.object(engine_module, "REFRESH_WAIT", 5.0):
            texts, _ = self.search(rules, query="people review")
        gate.join()
        self.assertIn("Three people review a change.", texts)
        self.assertNotIn("Two people review a change.", texts)
        self.assertIn("slow", [row["id"] for row in self.engine.status()["indexing"]], "still being read")

    def test_a_changed_section_answers_with_its_old_text_until_the_new_one_is_written(self):
        slow = self.source("slow", guide(3))
        self.embedder.open.set()
        self.index(slow)
        self.embedder.open.clear()
        write(self.base / "slow", {"docs/guide.md": "# Part 0\n\nGATED new text of part 0.\n\n# Renamed\n\nGATED guide of part 1.\n"})
        self.again(slow)
        texts, reading = self.search(slow)
        self.assertEqual(sorted(texts), [f"GATED guide of part {i}." for i in range(3)])
        self.assertTrue(reading["slow"]["answers"])
        self.embedder.open.set()
        wait_until(lambda: not self.engine.working, step=0.01)
        self.assertEqual(self.search(slow), (["GATED guide of part 1.", "GATED new text of part 0."], {}))

    def test_searches_join_the_read_that_runs_and_an_index_reads_again_after_it(self):
        slow = self.source("slow", guide(5))
        planned = mock.patch.object(Indexer, "plan", autospec=True, side_effect=Indexer.plan)
        with planned as plan:
            self.search(slow)
            self.search(slow)
            self.assertEqual(plan.call_count, 1)
            write(self.base / "slow", {"docs/late.md": "# Late\n\nWritten since the read began.\n"})
            task = self.engine.index_local(str(self.base), [slow])
            self.embedder.open.set()
            wait_until(lambda: task.state == "done", step=0.01)
            self.assertEqual(plan.call_count, 2)
        self.assertIn("Written since the read began.", self.search(slow)[0])

    def test_an_edit_made_while_its_source_is_read_is_found_by_the_search_that_follows(self):
        slow = self.source("slow", guide(5))
        with mock.patch.object(engine_module, "REFRESH_EVERY", 0.3):
            self.search(slow)                                  # 0.5 second, and the read goes on
            write(self.base / "slow", {"docs/late.md": "# Late\n\nWritten since the read began.\n"})
            self.embedder.open.set()
            wait_until(lambda: not self.engine.working, step=0.001)
            with mock.patch.object(engine_module, "REFRESH_WAIT", 10.0), \
                    mock.patch("time.time", return_value=time.time() - 3600):         # a busy machine, set an hour back
                self.assertIn("Written since the read began.", self.search(slow)[0])

    def test_a_rebuild_answers_nothing_until_it_ends(self):
        slow = self.source("slow", guide(5))
        self.embedder.open.set()
        self.index(slow)
        self.embedder.open.clear()
        self.embedder.waiting.clear()
        self.engine.index_local(str(self.base), [slow], rebuild=True)
        self.assertTrue(self.embedder.waiting.wait(10))
        texts, reading = self.search(slow)
        self.assertEqual((texts, reading["slow"]["answers"]), ([], False))

    def test_a_read_that_failed_is_told_by_the_next(self):
        rules, slow = self.source("rules", RULES), self.source("slow", guide(5))
        self.search(rules, slow)
        self.embedder.fails = True
        self.embedder.allowed.release()
        wait_until(lambda: not self.engine.working, step=0.01)
        texts, reading = self.search(rules, slow)
        self.assertEqual((len(texts), reading["slow"]["error"]), (2, "the endpoint went away"))
        self.embedder.open.set()
        wait_until(lambda: not self.engine.working, step=0.01)
        with self.assertRaisesRegex(EmbedderError, "went away"):              # it fails while the search waits
            self.search(rules, slow)
        self.embedder.fails = False
        self.assertEqual(self.search(rules, slow)[1], {})

    def test_what_is_whole_is_forgotten_with_the_points_it_names(self):
        rules, other = self.source("rules", RULES), self.source("other", RULES)
        self.index(rules, other)
        key = lambda source: (source["id"], source["ref"])      # noqa: E731
        self.assertEqual(self.engine.whole(self.engine.default.collection), {key(rules), key(other)})
        kept = self.started(HashEmbedder(), "home", store=self.engine.store._store)
        self.assertEqual(kept.whole(kept.default.collection), {key(rules), key(other)}, "the service started again")
        self.engine.drop_source("other")
        self.assertEqual(self.engine.whole(self.engine.default.collection), {key(rules)})
        emptied = self.started(HashEmbedder(), "home")
        self.assertEqual(emptied.whole(emptied.default.collection), set(), "index/ was removed by hand")

    def test_a_search_that_waited_for_the_model_waits_less_for_the_reads(self):
        rules, slow, waited = self.source("rules", RULES), self.source("slow", guide(5)), self.engine._await
        self.index(rules)

        def late(*args):
            time.sleep(0.6)
            return waited(*args)
        with mock.patch.object(self.engine, "_await", late):
            with mock.patch.multiple(engine_module, REFRESH_WAIT=1.0, REFRESH_LEAST=0.1):
                began = time.monotonic()
                self.search(slow)
                self.assertLess(time.monotonic() - began, 1.5)
            self.embedder.open.set()
            write(self.base / "rules", {"docs/rules.md": "# Reviews\n\nThree people review a change.\n"})
            self.again(rules)
            with mock.patch.multiple(engine_module, REFRESH_WAIT=0.1, REFRESH_LEAST=5.0):
                self.assertEqual(self.search(rules)[0], ["Three people review a change."])

    def test_a_model_that_loads_is_waited_for_a_while_then_named(self):
        engine, loaded = Engine(self.engine.settings, server=False), threading.Event()
        engine.store = self.engine.store
        self.addCleanup(loaded.set)
        with mock.patch.multiple(engine_module, MODEL_WAIT=0.2, build_embedder=lambda *_: loaded.wait(20)), \
                self.assertRaises(Loading) as caught:
            engine.search("x", [self.source("rules", RULES)])
        self.assertEqual(caught.exception.status, 503)
        self.assertIn("the model test:hashed-trigrams-64-w128 is still loading", str(caught.exception))


class TurnsTest(unittest.TestCase):
    def test_a_re_read_passes_first_then_a_small_source(self):
        turns, order, threads = Turns(), [], []

        def write(rank):
            with turns.batch(rank):
                order.append(rank)
        asked = [(FIRST_READ, 900), (FIRST_READ, 5), (REREAD, 40), (REREAD, 1), (FIRST_READ, 900)]
        with turns.batch((FIRST_READ, 2000)):
            for rank in asked:
                threads.append(threading.Thread(target=write, args=(rank,), daemon=True))
                threads[-1].start()
                wait_until(lambda: len(turns._waiting) == len(threads), timeout=5, step=0.001)
            self.assertEqual(order, [])
        for thread in threads:
            thread.join(5)
        self.assertEqual(order, sorted(asked))

    def test_no_read_starts_while_a_drop_waits_and_all_do_once_it_gave_up(self):
        turns, started = Turns(), threading.Event()

        def read():
            with turns.writing():
                started.set()
        with turns.writing():
            drop = turns.alone(0.3)
            result = []
            dropping = threading.Thread(target=lambda: result.append(drop.__enter__()))
            dropping.start()
            wait_until(lambda: turns._dropping, timeout=5, step=0.001)
            threading.Thread(target=read, daemon=True).start()
            self.assertFalse(started.wait(0.05))
            dropping.join(5)
            self.assertEqual(result, [False])
            self.assertTrue(started.wait(5))


class BatchTest(unittest.TestCase):
    SOURCE = Source("x", "local", "/x", "local:x")

    def sizes(self, seconds: float, files: dict) -> list:
        """The batches of an index whose embedder takes ``seconds`` a text, on a clock of the test's."""
        clock, sizes = [0.0], []

        class Timed(HashEmbedder):
            def embed_documents(self, texts):
                clock[0] += seconds * len(texts)
                sizes.append(len(texts))
                return super().embed_documents(texts)
        indexer = Indexer(InMemoryVectorStore(), Timed())
        with mock.patch("cortex_memory.indexer.time.monotonic", lambda: clock[0]):
            indexer.index(self.SOURCE, tree(files))
        return sizes

    def test_a_batch_is_cut_to_two_seconds_at_the_pace_measured(self):
        self.assertEqual(self.sizes(0.25, guide(40)), [FIRST_BATCH, 8, 8, 8, 8])
        self.assertEqual(self.sizes(0.5, guide(20)), [FIRST_BATCH, 4, 4, 4])
        self.assertEqual(self.sizes(5.0, guide(10)), [FIRST_BATCH, 1, 1])
        self.assertEqual(self.sizes(0.0, guide(200)), [FIRST_BATCH, BATCH, BATCH, BATCH])

    def test_a_longer_section_stays_whole(self):
        long = "# Long\n\n" + " ".join(f"word{i}" for i in range(3000))
        first, second = self.sizes(1.0, {"docs/a.md": "# A\n\nShort.\n", "docs/b.md": long})
        self.assertEqual(first, 1)
        self.assertGreater(second, 20)


def tree(files):
    return Tree(files, lambda path, limit=None: files[path].encode("utf-8"))


class Killed(Exception):
    pass


class Mortal(InMemoryVectorStore):
    """Writes and deletes one point at a time, as an embedded store does, and dies after ``left`` of them."""
    left = None

    def _one(self):
        if self.left is not None:
            if not self.left:
                raise Killed
            self.left -= 1

    def upsert(self, name, points):
        for point in points:
            self._one()
            super().upsert(name, [point])

    def delete(self, name, *, ids=None, where=None):
        if ids is None:
            return super().delete(name, where=where)
        for pid in ids:
            self._one()
            super().delete(name, ids=[pid])


class CutShortTest(unittest.TestCase):
    """An index killed at any of its writes, then run again, leaves what an uninterrupted one leaves."""
    LONG = " ".join(f"word{i}" for i in range(400))
    BEFORE = {"docs/a.md": f"# Long\n\n{LONG}\n\n# Kept\n\nThe same.\n\n# Gone\n\nIn the first alone.\n"}
    AFTER = {"docs/a.md": f"# Long\n\nNow {LONG} and more {LONG}\n\n# Kept\n\nThe same.\n\n# New\n\nIn the second alone.\n"}

    def index(self, store, files):
        indexer = Indexer(store, HashEmbedder(window=64), HashSparseEncoder())
        indexer.index(BatchTest.SOURCE, tree(files))
        return {pid: {k: v for k, v in payload.items() if k != "indexed_at"} for pid, payload in store.points(indexer.collection)}

    def test_it_leaves_what_an_uninterrupted_one_leaves(self):
        wanted = {name: self.index(Mortal(), files) for name, files in (("before", self.BEFORE), ("after", self.AFTER))}
        for first, killed, last in ((None, self.AFTER, "after"), (self.BEFORE, self.AFTER, "after"),
                                    (self.BEFORE, self.AFTER, "before"), (self.AFTER, self.BEFORE, "before")):
            deaths = 0
            while True:
                store = Mortal()
                if first:
                    self.index(store, first)
                store.left = deaths
                try:
                    self.index(store, killed)
                    break
                except Killed:
                    deaths += 1
                store.left = None
                self.assertEqual(self.index(store, self.AFTER if last == "after" else self.BEFORE), wanted[last],
                                 f"killed at write {deaths}, on the way to {last}")
            self.assertGreater(deaths, 10)


if __name__ == "__main__":
    unittest.main()
