"""A change of model (ADR-016 §9, 2026-12-29, phase 2): each source is answered by the model that holds it
whole, the wanted one first, and never by an external model in place of another."""

import contextlib
import dataclasses
import io
import json
import threading
import time
import unittest
import uuid
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from support import wait_until, write
from test_background import RULES, EngineCase, Gated, guide

from cortex_core.vectors import InMemoryVectorStore
from cortex_memory import cli, engine as engine_module
from cortex_memory.cli import reading_lines
from cortex_memory.embedders import EmbedderError
from cortex_memory.engine import Engine
from cortex_memory.models import stand_in
from cortex_memory.settings import load, model_of
from cortex_memory.testing import HashEmbedder, HashSparseEncoder
from cortex_memory.worker import build

FIRST, SECOND = "test:hashed-trigrams-64-w128", "test:hashed-trigrams-64-w64"


def built(model, settings):
    """A model in this process: what runs one in its own has its tests in ``test_side_by_side``."""
    return build(model, settings.sparse, "")


class ChangeCase(EngineCase):
    """One store and one data folder, that services of different settings open in turn."""

    def setUp(self):
        super().setUp()
        self.patched(build_embedder=built)
        self.store = InMemoryVectorStore()

    def patched(self, **names):
        patched = mock.patch.multiple(engine_module, **names)
        patched.start()
        self.addCleanup(patched.stop)

    def service(self, window=128, *, server=False, embedder=None, load_it=True, **extra) -> Engine:
        settings = load({"CORTEX_MEMORY_HOME": str(self.base / "shared"), "CORTEX_MEMORY_TESTING": "1",
                         "CORTEX_MEMORY_EMBEDDER": "testing", "CORTEX_MEMORY_EMBEDDER_WINDOW": str(window), **extra})
        engine = Engine(settings, server=server)
        with mock.patch.object(engine_module, "build_store", return_value=self.store):
            engine.open()
        if load_it:
            given = (embedder, HashSparseEncoder()) if embedder else built(model_of(settings), settings)
            with mock.patch.object(engine_module, "build_embedder", return_value=given):
                engine.load()
                with engine.ready():
                    pass
        self.addCleanup(self.ended, engine)
        if isinstance(embedder, Gated):
            self.addCleanup(embedder.open.set)                 # first: the engine ends once it is open
        return engine

    def gated(self, window=64) -> Gated:
        embedder = Gated()
        embedder.window, embedder.model_id = window, f"test:hashed-trigrams-64-w{window}"
        return embedder

    @staticmethod
    def own(engine):
        """What a command names of an external model: a call that names none does not reach one."""
        return asdict(engine.default.wanted) if engine.default.wanted.url else None

    def found(self, engine, *sources, query="GATED guide of part 3", limit=50):
        """Each source's models, among the hits; and what is being read, by id."""
        answer = engine.search(query, sources, limit=limit, model=self.own(engine))
        models = {}
        for hit in answer["hits"]:
            models.setdefault(hit["source"], set()).add(hit["model"])
        return models, {row["id"]: row for row in answer["indexing"]}


class LocalTest(ChangeCase):
    def test_each_source_is_answered_by_the_previous_model_then_by_the_new_one_never_by_both(self):
        rules, slow = self.source("rules", RULES), self.source("slow", guide(200))
        self.index(rules, slow, engine=self.service())
        embedder = self.gated()
        changed = self.service(64, embedder=embedder)
        seen = []
        for _ in range(40):
            models, reading = self.found(changed, rules, slow, query="a merge is a release")
            self.assertEqual({name: len(of) for name, of in models.items()}, {"rules": 1, "slow": 1}, "one model a source")
            self.assertTrue(all(row["answers"] for row in reading.values()), reading)
            seen.append(models["slow"].pop())
            if "slow" not in reading:
                break
            embedder.allowed.release()
        self.assertEqual(sorted(set(seen), key=seen.index), [FIRST, SECOND])
        self.assertGreater(seen.count(FIRST), 1, "while the new collection fills")
        merge = {"query": "a merge is a release"}
        self.assertEqual(self.found(changed, rules, slow, **merge), ({"rules": {SECOND}, "slow": {SECOND}}, {}))
        self.assertEqual(self.found(self.service(), rules, slow, **merge)[0], {"rules": {FIRST}, "slow": {FIRST}}, "back")

    def test_the_previous_collection_is_not_updated(self):
        slow = self.source("slow", guide(5))
        self.index(slow, engine=self.service())
        embedder = self.gated()
        changed = self.service(64, embedder=embedder)
        write(self.base / "slow", {"docs/guide.md": guide(5, "manual")["docs/guide.md"]})
        self.assertTrue(all("guide" in text for text in self.search(slow, engine=changed)[0]))
        embedder.open.set()
        wait_until(lambda: not changed.working, step=0.01)
        self.assertTrue(all("manual" in text for text in self.search(slow, engine=changed)[0]))

    def test_of_several_models_the_one_that_read_the_source_whole_last_answers(self):
        slow = self.source("slow", guide(5))
        for day, window in ((3, 128), (2, 96), (1, 80)):
            with mock.patch.object(engine_module, "now", lambda *_: f"2026-01-0{day}T00:00:00+00:00"):
                self.index(slow, engine=self.service(window))
        changed = self.service(64, embedder=self.gated())
        self.assertEqual(self.found(changed, slow)[0], {"slow": {FIRST}}, "by its date: neither the last name nor the last read here")

    def test_lists_of_two_models_merge_by_rank(self):
        rules, slow = self.source("rules", guide(6, "rule")), self.source("slow", guide(6))
        self.index(slow, engine=self.service())
        embedder = self.gated()
        changed = self.service(64, embedder=embedder)
        embedder.open.set()
        self.index(rules, engine=changed)
        embedder.open.clear()
        hits = changed.search("GATED guide of part 3", [rules, slow], limit=5)["hits"]
        self.assertEqual([hit["source"] for hit in hits], ["rules", "slow", "rules", "slow", "rules"])
        alone = changed.search("GATED guide of part 3", [slow], limit=2)["hits"]
        self.assertEqual([hits[1], hits[3]], alone, "each list in its own order")

    def test_a_rebuild_keeps_what_another_model_holds(self):
        slow = self.source("slow", guide(5))
        self.index(slow, engine=self.service())
        embedder = self.gated()
        changed = self.service(64, embedder=embedder)
        embedder.open.set()
        self.index(slow, engine=changed)
        embedder.open.clear()
        embedder.waiting.clear()
        changed.index_local(str(self.base), [slow], rebuild=True)
        self.assertTrue(embedder.waiting.wait(10))
        self.assertEqual(self.found(changed, slow)[0], {"slow": {FIRST}})

    def test_the_previous_model_answers_while_the_new_one_loads_and_one_that_failed_is_told(self):
        slow = self.source("slow", guide(5))
        self.index(slow, engine=self.service())
        changed, arrived = self.service(64, load_it=False), threading.Event()

        def late(model, settings):
            if model.window == 64:
                arrived.wait(20)
                raise EmbedderError("no network")
            return built(model, settings)
        self.addCleanup(arrived.set)
        with mock.patch.object(engine_module, "build_embedder", late):
            changed.load()
            models, reading = self.found(changed, slow)
            self.assertEqual((models, reading["slow"]["answers"]), ({"slow": {FIRST}}, True))
            self.assertEqual(changed.status()["model_state"], "loading")
            changed.drop_source("another")                     # a download holds back no drop
            arrived.set()
            with self.assertRaisesRegex(EmbedderError, "no network"), changed.ready():
                pass
            with self.assertRaisesRegex(EmbedderError, "no network"):
                self.found(changed, slow)

    def test_a_source_never_read_holds_back_none_that_the_previous_model_answers_for(self):
        slow, new = self.source("slow", guide(5)), self.source("new", RULES)
        self.index(slow, engine=self.service())
        changed, arrived = self.service(64, load_it=False), threading.Event()
        self.addCleanup(arrived.set)

        def late(model, settings):
            if model.window == 64:
                arrived.wait(20)
            return built(model, settings)
        with mock.patch.multiple(engine_module, build_embedder=late, MODEL_WAIT=8.0, REFRESH_WAIT=0.2):
            changed.load()
            began = time.monotonic()
            models, reading = self.found(changed, slow, new)
            self.assertLess(time.monotonic() - began, 6, "it waits for no model that only the new source needs")
            self.assertEqual((models, reading["new"]["answers"]), ({"slow": {FIRST}}, False))
            with mock.patch.object(engine_module, "MODEL_WAIT", 0.2), self.assertRaisesRegex(engine_module.Loading, "still loading"):
                self.found(changed, new)
            arrived.set()
            wait_until(lambda: not changed.working, step=0.01)

    def test_a_model_is_waited_for_when_it_holds_a_source_though_another_answers_for_the_rest(self):
        rules, slow = self.source("rules", RULES), self.source("slow", guide(5))
        self.index(slow, engine=self.service())
        self.index(rules, engine=self.service(64))
        again = self.service(64, load_it=False)
        with mock.patch.object(engine_module, "build_embedder", side_effect=lambda model, settings: (
                time.sleep(1.5 * (model.window == 64)), built(model, settings))[1]), \
                mock.patch.object(engine_module, "REFRESH_WAIT", 0.2):
            self.assertIn("rules", self.found(again, rules, slow, query="a merge is a release")[0])
        wait_until(lambda: not again.working, step=0.01)

    def test_a_previous_model_that_does_not_load_holds_back_no_other_source_and_is_told(self):
        rules, slow = self.source("rules", RULES), self.source("slow", guide(5))
        self.index(slow, engine=self.service())
        embedder = self.gated()
        changed = self.service(64, embedder=embedder)
        self.index(rules, engine=changed)
        gate = threading.Event()

        def gone(*_):
            gate.wait(20)
            raise EmbedderError("its files are gone")
        self.addCleanup(gate.set)
        with mock.patch.multiple(engine_module, build_embedder=gone, MODEL_WAIT=0.2):
            models, reading = self.found(changed, rules, slow)
            self.assertEqual((models, reading["slow"]["answers"]), ({"rules": {SECOND}}, False))
            self.assertIn(f"{FIRST} is loading", reading["slow"]["error"])
            gate.set()
            wait_until(lambda: all(model.state != "loading" for model in changed.models.values()), step=0.01)
        models, reading = self.found(changed, rules, slow)
        self.assertEqual(models, {"rules": {SECOND}})
        self.assertIn("its files are gone", reading["slow"]["error"])
        self.assertTrue(any("its files are gone" in line for line in changed.status([rules, slow])["warnings"]))

    def test_status_names_the_sources_not_read_again(self):
        rules, slow = self.source("rules", RULES), self.source("slow", guide(100))
        self.index(rules, slow, engine=self.service())
        embedder = self.gated()
        changed = self.service(64, embedder=embedder)
        task = changed.index_local(str(self.base / "rules"), [rules])        # a project of its own
        wait_until(lambda: task.state == "done", step=0.01)
        changed.index_local(str(self.base), [slow])
        self.found(changed, slow)
        self.assertEqual([row["model"] for row in changed.status()["models"]], [SECOND, FIRST])
        data = changed.status()
        self.assertEqual({row["id"]: (row["model"], row["docs"]) for row in data["sources"]},
                         {"rules": (SECOND, 2), "slow": (FIRST, 100)})
        self.assertEqual(data["warnings"], [], "a collection that a source answers from is not stale")
        self.assertEqual(changed.drop_stale()["collections"] if not changed.working else [], [])
        embedder.open.set()
        wait_until(lambda: not changed.working, step=0.01)
        self.assertIn("--drop-stale", changed.status()["warnings"][0])
        self.assertEqual(len(changed.drop_stale()["collections"]), 1)
        self.assertEqual((changed.status()["warnings"], [row["model"] for row in changed.status()["models"]]), ([], [SECOND]))


class Listening(BaseHTTPRequestHandler):
    """An external embedder's endpoint, which counts what it receives."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.received.append(body)
        if hasattr(self.server, "keys"):
            self.server.keys.append(self.headers["Authorization"])
        if getattr(self.server, "refuses", False):                       # and quotes the key, as some do
            return self.send_error(401, explain=f"wrong key: {self.headers['Authorization']}")
        texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
        vectors = HashEmbedder().embed_documents(texts)
        answer = json.dumps({"data": [{"index": i, "embedding": v} for i, v in enumerate(vectors)]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args):
        pass


class ExternalTest(ChangeCase):
    def setUp(self):
        super().setUp()
        self.endpoint = HTTPServer(("127.0.0.1", 0), Listening)
        self.endpoint.received = []
        threading.Thread(target=self.endpoint.serve_forever, daemon=True).start()
        self.addCleanup(self.endpoint.server_close)
        self.addCleanup(self.endpoint.shutdown)
        self.external = {"CORTEX_MEMORY_EMBEDDER": "openai-compatible", "CORTEX_MEMORY_EMBEDDER_MODEL": "m",
                         "CORTEX_MEMORY_SPARSE": "off",             # fastembed's BM25 is downloaded
                         "CORTEX_MEMORY_EMBEDDER_URL": f"http://127.0.0.1:{self.endpoint.server_port}/v1"}

    def test_no_external_model_is_asked_in_place_of_another(self):
        slow = self.source("slow", guide(5))
        before = self.service(**self.external)
        self.index(slow, engine=before, model=self.own(before))
        self.assertEqual(list(self.found(before, slow)[0]), ["slow"])
        self.assertTrue(self.endpoint.received, "the endpoint is the one asked")
        self.endpoint.received.clear()
        changed = self.service(64, embedder=self.gated())
        models, reading = self.found(changed, slow)
        self.assertEqual((models, reading["slow"]["answers"]), ({}, False))
        changed.status()
        self.assertEqual((self.endpoint.received, list(changed.models)), ([], [changed.default.wanted]))

    def test_a_local_model_answers_until_the_external_one_holds_the_source(self):
        slow = self.source("slow", guide(5))
        self.index(slow, engine=self.service())
        changed = self.service(**self.external)
        with mock.patch.object(engine_module, "REFRESH_WAIT", 5.0):
            self.index(slow, engine=changed, model=self.own(changed))
            self.assertEqual(self.found(changed, slow)[0], {"slow": {changed.default.id}})

    def test_a_call_that_names_no_model_reaches_no_external_one(self):
        slow = self.source("slow", guide(5))
        engine = self.service(**self.external)
        self.endpoint.received.clear()                         # its own load asks for the dimension
        for ask in (lambda: engine.search("a question", [slow]), lambda: engine.index_local(str(self.base), [slow])):
            with self.assertRaisesRegex(engine_module.Refused, "names no model.*restarted"):
                ask()
        self.assertEqual(engine.status([slow])["model"], engine.default.id, "a status sends nothing")
        self.assertEqual((self.endpoint.received, engine.working), ([], False))
        self.assertEqual(engine.search("a question", [slow], model={"embedder": "testing", "window": 64})["hits"][0]["model"], SECOND)
        self.assertEqual(self.endpoint.received, [])
        server = self.service(server=True, **self.external)    # a server's own, for every caller
        self.assertEqual(server.search("a question", [{"id": "slow"}]), {"hits": [], "indexing": []})

    def test_a_model_s_id_is_known_before_it_loads(self):
        for given in (self.external, {**self.external, "CORTEX_MEMORY_EMBEDDER_DOCUMENT_PREFIX": "passage: "},
                      {**self.external, "CORTEX_MEMORY_EMBEDDER_WINDOW": "256"}, {"CORTEX_MEMORY_EMBEDDER": "testing"}):
            settings = load({"CORTEX_MEMORY_HOME": str(self.base), "CORTEX_MEMORY_TESTING": "1", **given})
            wanted = model_of(settings)
            self.assertEqual(wanted.id, built(wanted, settings)[0].model_id)
            self.assertEqual(stand_in(wanted.id, testing=True), None if "openai" in wanted.id else wanted)
        wanted = model_of(load({"CORTEX_MEMORY_EMBEDDER_MODEL": "sentence-transformers/paraphrase-multilingual-mpnet-base-v2"}))
        self.assertTrue(wanted.id.endswith("mpnet-base-v2@128"), "the window it was trained on")
        self.assertEqual(stand_in(wanted.id), wanted)
        self.assertIsNone(stand_in(FIRST), "the test embedder is for tests")


class ServerTest(ChangeCase):
    def push(self, engine, name, files, ref="main", commit="c1"):
        from cortex_memory.indexer import sections_of
        from cortex_memory.sources import Source, select, working_tree
        given = self.source(name, files)
        tree = working_tree(Source(name, "local", given["root"], given["ref"]))
        sections = [{"path": s.path, "heading": list(s.heading), "occurrence": s.occurrence, "cls": s.cls,
                     "hash": s.hash, "text": s.text} for s in sections_of(tree, select(tree, None))]
        return engine.push({"source": {"id": name, "kind": "git", "ref": ref}, "commit": commit, "sections": sections})

    def pushed(self, engine, name, files, **kwargs):
        task = self.push(engine, name, files, **kwargs)
        wait_until(lambda: task.state != "running", step=0.01)
        self.assertEqual(task.state, "done", task.error)

    def test_a_source_not_pushed_again_is_answered_by_the_previous_model_and_holds_back_none(self):
        before = self.service(server=True)
        self.pushed(before, "rules", RULES)
        self.pushed(before, "slow", guide(5), ref="develop")
        embedder = self.gated()
        changed = self.service(64, server=True, embedder=embedder)
        rules, slow, never = {"id": "rules"}, {"id": "slow"}, {"id": "never"}
        self.assertEqual(self.found(changed, rules, slow, never), ({"rules": {FIRST}, "slow": {FIRST}}, {}))
        task = self.push(changed, "rules", {"docs/rules.md": "# Reviews\n\nGATED review.\n"})
        self.assertTrue(embedder.waiting.wait(10))
        models, reading = self.found(changed, rules, slow)
        self.assertEqual((models, reading["rules"]["answers"]), ({"rules": {FIRST}, "slow": {FIRST}}, True))
        embedder.open.set()
        wait_until(lambda: task.state == "done", step=0.01)
        self.assertEqual(self.found(changed, rules, slow), ({"rules": {SECOND}, "slow": {FIRST}}, {}))
        data = changed.status()
        self.assertEqual([(row["id"], row["ref"], row["model"], row["docs"], row["commit"]) for row in data["sources"]],
                         [("rules", "main", SECOND, 1, "c1"), ("slow", "develop", FIRST, 5, "c1")])
        self.assertEqual((data["sources"][1]["wanted"], data["warnings"]), (SECOND, []))

    def test_a_new_model_that_failed_is_told_and_the_previous_one_does_not_stand_in(self):
        write(self.base, {"models.toml": '[[model]]\nsources = ["rules"]\nembedder = "testing"\nwindow = 32\n'})
        extra = {"CORTEX_MEMORY_SOURCE_MODELS": str(self.base / "models.toml")}
        before = self.service(server=True, **extra)
        self.pushed(before, "rules", RULES)
        self.pushed(before, "slow", guide(5))
        changed, fails = self.service(64, server=True, load_it=False, **extra), threading.Event()
        rules, slow = {"id": "rules"}, {"id": "slow"}
        self.addCleanup(fails.set)

        def gone(model, settings):
            if model.window == 64:
                fails.wait(20)
                raise EmbedderError("its files are gone")
            return built(model, settings)

        def ended():
            fails.set()
            wait_until(lambda: changed.default.state != "loading", step=0.01)
        with mock.patch.multiple(engine_module, build_embedder=gone, REFRESH_WAIT=0.2), mock.patch("cortex_memory.models.RETRY", 0.0):
            self.assertEqual(self.found(changed, slow)[0], {"slow": {FIRST}}, "while it loads")
            ended()
            fails.clear()                                      # tried again, and slow to fail: that hides nothing
            models, reading = self.found(changed, rules, slow, query="a merge is a release")
            self.assertEqual((list(models), reading["slow"]["answers"]), (["rules"], False))
            self.assertIn("its files are gone", reading["slow"]["error"])
            with self.assertRaisesRegex(EmbedderError, "its files are gone"):
                self.found(changed, slow)
            self.assertEqual({row["id"]: bool(row["model"]) for row in changed.status()["sources"]}, {"rules": True, "slow": False})
            ended()
        changed.default._again = 0.0
        self.assertEqual(self.found(changed, slow)[0], {"slow": {FIRST}}, "it loads: the source waits for its next push")

    def test_the_first_search_waits_for_the_previous_model_longer_than_for_a_read(self):
        self.pushed(self.service(server=True), "slow", guide(5))
        changed = self.service(64, server=True)
        with mock.patch.object(engine_module, "build_embedder",
                               side_effect=lambda *given: time.sleep(1) or built(*given)):
            self.assertEqual(self.found(changed, {"id": "slow"}), ({"slow": {FIRST}}, {}))

    def test_the_previous_model_is_not_waited_for_once_the_new_one_failed(self):
        self.pushed(self.service(server=True), "slow", guide(5))
        changed, asked, both = self.service(64, server=True, load_it=False), [], threading.Event()

        def gone(model, settings):
            asked.append(model.window)
            if model.window == 64:
                both.wait(20)
                raise EmbedderError("its files are gone")
            both.set()
            time.sleep(4)
            return built(model, settings)
        with mock.patch.object(engine_module, "build_embedder", gone):
            for loaded in ([64, 128], [64]):                   # the second time it is known, and tried again
                asked.clear()
                changed.default._again, began = 0.0, time.monotonic()
                with self.assertRaisesRegex(EmbedderError, "its files are gone"):
                    self.found(changed, {"id": "slow"})
                self.assertLess(time.monotonic() - began, 3)
                self.assertEqual(sorted(asked), sorted(loaded))
                for model in changed.models.values():
                    model.wait()
                    model.rest(0.0)
        changed.default._again = 0.0                           # its files are back: the previous one answers again
        with mock.patch.object(engine_module, "build_embedder", side_effect=lambda *given: time.sleep(0.5) or built(*given)), \
                mock.patch.object(engine_module, "REFRESH_WAIT", 5.0):
            self.assertEqual(self.found(changed, {"id": "slow"}), ({"slow": {FIRST}}, {}))

    def test_a_model_that_is_back_during_a_search_hides_no_source(self):
        """The previous model is not loaded for one that failed: once that one is back, it is."""
        self.pushed(self.service(server=True), "slow", guide(5))
        changed = self.service(64, server=True)
        self.pushed(changed, "rules", RULES)
        changed.default.rest(0.0)
        with mock.patch.object(engine_module, "build_embedder", side_effect=EmbedderError("no network")):
            changed.default.start().wait()
        changed.default._again = 0.0
        with mock.patch.multiple(engine_module, build_embedder=lambda *given: time.sleep(1) or built(*given), REFRESH_WAIT=0.2):
            self.assertEqual(self.found(changed, {"id": "rules"}, {"id": "slow"}, query="a merge is a release"),
                             ({"rules": {SECOND}, "slow": {FIRST}}, {}))

    def test_status_names_a_model_that_failed_for_a_source_never_pushed(self):
        write(self.base, {"models.toml": '[[model]]\nsources = ["rules"]\nembedder = "testing"\nwindow = 64\n'})
        engine = self.service(server=True, CORTEX_MEMORY_SOURCE_MODELS=str(self.base / "models.toml"))
        with mock.patch.object(engine_module, "build_embedder", side_effect=EmbedderError("no network")):
            engine._entry(engine.source_models["rules"]).start().wait()
        warned, = engine.status([{"id": "rules"}])["warnings"]
        self.assertIn(f"{SECOND} did not load", warned)
        self.assertEqual(engine.status([{"id": "other"}])["warnings"], [], "it is none of this one's")

    def test_a_push_to_1_11_since_is_what_answers_until_the_next(self):
        write(self.base, {"models.toml": '[[model]]\nsources = ["rules"]\nembedder = "testing"\nwindow = 64\n'})
        own = {"CORTEX_MEMORY_SOURCE_MODELS": str(self.base / "models.toml")}
        rules, path = {"id": "rules"}, self.base / "shared/state.json"
        for changed in (dict(window=64), own):
            with self.subTest(changed=changed):
                write(path.parent, {path.name: "{}"})
                for info in self.store.collections():
                    self.store.drop_collection(info.name)
                self.pushed(self.service(server=True, **changed), "rules", {"docs/a.md": "# A\n\nThe second text.\n"})
                self.pushed(self.service(server=True), "rules", {"docs/a.md": "# A\n\nThe third text.\n"}, commit="c3")
                state = json.loads(path.read_text(encoding="utf-8"))
                del state[self.service(server=True, load_it=False).default.collection]["rules"]["at"]          # by 1.11
                write(path.parent, {path.name: json.dumps(state)})
                again = self.service(server=True, load_it=False, **changed)
                with mock.patch.object(Engine, "_moved", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    again._prepare()                           # cut short: taken again
                for _ in range(2):                             # and as well after a restart
                    again = self.service(server=True, **changed)
                    self.assertEqual([hit["text"] for hit in again.search("text", [rules])["hits"]], ["The third text."])
                    row, = again.status()["sources"]
                    self.assertEqual((row["model"], row["wanted"]), (FIRST, SECOND))
                    self.assertEqual(sorted(info.points for info in self.store.collections()), [0, 1])
                self.pushed(again, "rules", {"docs/a.md": "# A\n\nThe fourth text.\n"}, commit="c4")
                again = self.service(server=True, **changed)
                self.assertEqual([hit["text"] for hit in again.search("text", [rules])["hits"]], ["The fourth text."])

    def test_a_push_to_1_11_since_drops_nothing_at_its_commit_nor_of_another_machine(self):
        self.pushed(self.service(64, server=True), "rules", RULES)
        path, elsewhere = self.base / "shared/state.json", "cortex_documents__elsewhere"
        state = json.loads(path.read_text(encoding="utf-8"))
        ours, = state
        self.store.ensure_collection(elsewhere, model_id="openai-compatible:elsewhere/m@512", dimension=4, sparse=False)
        theirs = [dataclasses.replace(point, id=str(uuid.uuid4()), payload={**point.payload, "ref": "local:theirs"})
                  for point in self.store.read(ours)]
        self.store.upsert(ours, theirs)
        held = self.store.count(ours)
        for commit, left in (("c1", held), ("c2", held - len(theirs))):
            state[elsewhere] = {"rules": {k: v for k, v in state[ours]["rules"].items() if k != "at"} | {"commit": commit}}
            write(path.parent, {path.name: json.dumps(state)})
            again = self.service(64, server=True)
            self.assertEqual((list(self.found(again, {"id": "rules"}, query="a merge")[0]), self.store.count(ours)),
                             (["rules"] if commit == "c1" else [], left))
        self.assertEqual({point.payload["ref"] for point in self.store.read(ours)}, {"local:theirs"})

    def test_of_two_pushes_to_1_11_since_the_last_one_counts(self):
        self.pushed(self.service(64, server=True), "rules", RULES, commit="c2")
        path = self.base / "shared/state.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        (ours, rows), = state.items()
        for name, commit, when in (("last", "c3", "2027-01-02"), ("first", "c2", "2027-01-01")):        # with two models
            state[name] = {"rules": {**{k: v for k, v in rows["rules"].items() if k != "at"}, "commit": commit, "indexed_at": when}}
        write(path.parent, {path.name: json.dumps(state)})
        self.service(64, server=True)
        self.assertEqual((self.store.count(ours), json.loads(path.read_text(encoding="utf-8"))[ours]), (0, {}))

    def test_the_first_search_of_all_waits_for_its_model(self):
        slow, changed = self.source("slow", guide(5)), self.service(load_it=False)
        with mock.patch.multiple(engine_module, REFRESH_WAIT=0.2, REFRESH_LEAST=5.0,
                                 build_embedder=lambda *given: time.sleep(1) or built(*given)):
            self.assertEqual(self.found(changed, slow), ({"slow": {FIRST}}, {}))

    def test_a_model_that_no_source_can_be_answered_with_is_not_waited_for(self):
        write(self.base, {"models.toml": '[[model]]\nsources = ["rules"]\nembedder = "testing"\nwindow = 32\n'})
        extra = {"CORTEX_MEMORY_SOURCE_MODELS": str(self.base / "models.toml")}
        before = self.service(server=True, **extra)
        self.pushed(before, "rules", RULES)
        self.pushed(before, "slow", guide(5))
        path = self.base / "shared/state.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        self.store.ensure_collection("cortex_documents__elsewhere", model_id="openai-compatible:elsewhere/m@512", dimension=4, sparse=False)
        state["cortex_documents__elsewhere"] = state.pop(before.default.collection)
        write(path.parent, {path.name: json.dumps(state)})
        changed, arrived = self.service(64, server=True, load_it=False, **extra), threading.Event()
        self.addCleanup(arrived.set)

        def late(model, settings):
            if model.window == 64:
                arrived.wait(20)
            return built(model, settings)
        with mock.patch.multiple(engine_module, build_embedder=late, MODEL_WAIT=8.0, REFRESH_WAIT=0.2):
            began = time.monotonic()
            models, reading = self.found(changed, {"id": "rules"}, {"id": "slow"}, query="a merge is a release")
            self.assertLess(time.monotonic() - began, 6)
            self.assertEqual((list(models), reading["slow"]["answers"]), (["rules"], False))
            arrived.set()
            wait_until(lambda: changed.default.state == "ready", step=0.01)

    def test_a_source_that_only_an_external_model_holds_is_named(self):
        self.pushed(self.service(server=True), "slow", guide(5))
        state = json.loads((self.base / "shared/state.json").read_text(encoding="utf-8"))
        (rows,) = state.values()
        self.store.ensure_collection("cortex_documents__elsewhere", model_id="openai-compatible:elsewhere/m@512",
                                     dimension=4, sparse=False)
        write(self.base / "shared", {"state.json": json.dumps({"cortex_documents__elsewhere": rows})})
        changed = self.service(64, server=True)
        models, reading = self.found(changed, {"id": "slow"})
        self.assertEqual((models, reading["slow"]["answers"], reading["slow"]["done"]), ({}, False, None))
        self.assertEqual(reading_lines(reading.values()),
                         ["does not answer: slow: it was not pushed again since the change of model"])
        (row,) = changed.status()["sources"]
        self.assertEqual((row["id"], row["ref"], row["model"], row["docs"], row["commit"]), ("slow", "main", "", 0, "c1"))
        said = io.StringIO()
        with mock.patch.multiple(cli, connect=lambda _: mock.Mock(request=lambda *_, **__: changed.status()),
                                 _sources=lambda *_: []), contextlib.redirect_stdout(said):
            cli.cmd_status(changed.settings, mock.Mock(json=False))
        self.assertIn("not pushed again since the change of model: no model here answers for it", said.getvalue())


del EngineCase, ChangeCase                                    # bases, with no test of their own


if __name__ == "__main__":
    unittest.main()
