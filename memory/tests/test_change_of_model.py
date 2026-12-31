"""A change of model (ADR-016 §9, 2026-12-29, phase 2): each source is answered by the model that holds it
whole, the wanted one first, and never by an external model in place of another."""

import contextlib
import io
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from support import wait_until, write
from test_background import RULES, EngineCase, Gated, guide

from cortex_core.vectors import InMemoryVectorStore
from cortex_memory import cli, engine as engine_module
from cortex_memory.cli import reading_lines
from cortex_memory.embedders import EmbedderError
from cortex_memory.engine import Engine, build_embedder, model_id, settings_of
from cortex_memory.settings import load
from cortex_memory.testing import HashEmbedder, HashSparseEncoder

FIRST, SECOND = "test:hashed-trigrams-64-w128", "test:hashed-trigrams-64-w64"


class ChangeCase(EngineCase):
    """One store and one data folder, that services of different settings open in turn."""

    def setUp(self):
        super().setUp()
        self.store = InMemoryVectorStore()

    def service(self, window=128, *, server=False, embedder=None, load_it=True, **extra) -> Engine:
        settings = load({"CORTEX_MEMORY_HOME": str(self.base / "shared"), "CORTEX_MEMORY_TESTING": "1",
                         "CORTEX_MEMORY_EMBEDDER": "testing", "CORTEX_MEMORY_EMBEDDER_WINDOW": str(window), **extra})
        engine = Engine(settings, server=server)
        with mock.patch.object(engine_module, "build_store", return_value=self.store):
            engine.open()
        if load_it:
            built = (embedder, HashSparseEncoder()) if embedder else build_embedder(settings)
            with mock.patch.object(engine_module, "build_embedder", return_value=built):
                engine.load()
                engine.require()
        self.addCleanup(self.ended, engine)
        if isinstance(embedder, Gated):
            self.addCleanup(embedder.open.set)                 # first: the engine ends once it is open
        return engine

    def gated(self, window=64) -> Gated:
        embedder = Gated()
        embedder.window, embedder.model_id = window, f"test:hashed-trigrams-64-w{window}"
        return embedder

    def found(self, engine, *sources, query="GATED guide of part 3", limit=50):
        """Each source's models, among the hits; and what is being read, by id."""
        answer = engine.search(query, sources, limit=limit)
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
            with mock.patch.object(engine_module, "now", return_value=f"2026-01-0{day}T00:00:00+00:00"):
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

        def built(settings):
            if settings.embedder_window == 64:
                arrived.wait(20)
                raise EmbedderError("no network")
            return build_embedder(settings)
        self.addCleanup(arrived.set)
        with mock.patch.object(engine_module, "build_embedder", side_effect=built):
            changed.load()
            models, reading = self.found(changed, slow)
            self.assertEqual((models, reading["slow"]["answers"]), ({"slow": {FIRST}}, True))
            self.assertEqual(changed.status()["model_state"], "loading")
            changed.drop_source("another")                     # a download holds back no drop
            arrived.set()
            with self.assertRaisesRegex(EmbedderError, "no network"):
                changed.require()
            with self.assertRaisesRegex(EmbedderError, "no network"):
                self.found(changed, slow)

    def test_a_previous_model_that_does_not_load_holds_back_no_other_source_and_is_told(self):
        rules, slow = self.source("rules", RULES), self.source("slow", guide(5))
        self.index(slow, engine=self.service())
        embedder = self.gated()
        changed = self.service(64, embedder=embedder)
        self.index(rules, engine=changed)
        gate = threading.Event()

        def built(settings):
            gate.wait(20)
            raise EmbedderError("its files are gone")
        self.addCleanup(gate.set)
        with mock.patch.multiple(engine_module, build_embedder=built, MODEL_WAIT=0.2):
            models, reading = self.found(changed, rules, slow)
            self.assertEqual((models, reading["slow"]["answers"]), ({"rules": {SECOND}}, False))
            self.assertIn(f"{FIRST} is loading", reading["slow"]["error"])
            gate.set()
            wait_until(lambda: all(model.ready.is_set() for model in changed.others.values()), step=0.01)
        models, reading = self.found(changed, rules, slow)
        self.assertEqual(models, {"rules": {SECOND}})
        self.assertIn("its files are gone", reading["slow"]["error"])
        self.assertTrue(any("its files are gone" in line for line in changed.status()["warnings"]))

    def test_status_names_the_sources_not_read_again(self):
        rules, slow = self.source("rules", RULES), self.source("slow", guide(100))
        self.index(rules, slow, engine=self.service())
        embedder = self.gated()
        changed = self.service(64, embedder=embedder)
        task = changed.index_local(str(self.base / "rules"), [rules])        # a project of its own
        wait_until(lambda: task.state == "done", step=0.01)
        changed.index_local(str(self.base), [slow])
        self.found(changed, slow)
        self.assertEqual(len(changed.others), 1)
        data = changed.status()
        self.assertEqual({row["id"]: (row["model"], row["docs"]) for row in data["sources"]},
                         {"rules": (SECOND, 2), "slow": (FIRST, 100)})
        self.assertEqual(len(data["warnings"]), 1)
        self.assertIn("1 source still answers from it", data["warnings"][0])
        embedder.open.set()
        wait_until(lambda: not changed.working, step=0.01)
        self.assertIn("--drop-stale", changed.status()["warnings"][0])
        self.assertEqual(len(changed.drop_stale()["collections"]), 1)
        self.assertEqual((changed.status()["warnings"], changed.others), ([], {}), "its model is let go too")


class Listening(BaseHTTPRequestHandler):
    """An external embedder's endpoint, which counts what it receives."""

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.received.append(body)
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
        self.index(slow, engine=before)
        self.assertEqual(list(self.found(before, slow)[0]), ["slow"])
        self.assertTrue(self.endpoint.received, "the endpoint is the one asked")
        self.endpoint.received.clear()
        changed = self.service(64, embedder=self.gated())
        models, reading = self.found(changed, slow)
        self.assertEqual((models, reading["slow"]["answers"]), ({}, False))
        changed.status()
        self.assertEqual((self.endpoint.received, changed.others), ([], {}))

    def test_a_local_model_answers_until_the_external_one_holds_the_source(self):
        slow = self.source("slow", guide(5))
        self.index(slow, engine=self.service())
        changed = self.service(**self.external)
        with mock.patch.object(engine_module, "REFRESH_WAIT", 5.0):
            self.index(slow, engine=changed)
            self.assertEqual(self.found(changed, slow)[0], {"slow": {changed.wanted.id}})

    def test_a_model_s_id_is_known_before_it_loads(self):
        for given in (self.external, {**self.external, "CORTEX_MEMORY_EMBEDDER_DOCUMENT_PREFIX": "passage: "},
                      {**self.external, "CORTEX_MEMORY_EMBEDDER_WINDOW": "256"}, {"CORTEX_MEMORY_EMBEDDER": "testing"}):
            settings = load({"CORTEX_MEMORY_HOME": str(self.base), "CORTEX_MEMORY_TESTING": "1", **given})
            self.assertEqual(model_id(settings), build_embedder(settings)[0].model_id)
            local = settings_of(settings, model_id(settings))
            self.assertEqual(local and model_id(local), None if "openai" in model_id(settings) else model_id(settings))
        settings = load({"CORTEX_MEMORY_HOME": str(self.base),
                         "CORTEX_MEMORY_EMBEDDER_MODEL": "sentence-transformers/paraphrase-multilingual-mpnet-base-v2"})
        self.assertTrue(model_id(settings).endswith("mpnet-base-v2@128"), "the window it was trained on")
        self.assertEqual(model_id(settings_of(settings, model_id(settings))), model_id(settings))
        self.assertIsNone(settings_of(settings, FIRST), "the test embedder is for tests")


class ServerTest(ChangeCase):
    def push(self, engine, name, files, ref="main"):
        from cortex_memory.indexer import sections_of
        from cortex_memory.sources import Source, select, working_tree
        given = self.source(name, files)
        tree = working_tree(Source(name, "local", given["root"], given["ref"]))
        sections = [{"path": s.path, "heading": list(s.heading), "occurrence": s.occurrence, "cls": s.cls,
                     "hash": s.hash, "text": s.text} for s in sections_of(tree, select(tree, None))]
        return engine.push({"source": {"id": name, "kind": "git", "ref": ref}, "commit": "c1", "sections": sections})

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
        self.assertIn("1 source still answers from it, not pushed again", data["warnings"][0])

    def test_the_first_search_waits_for_the_previous_model_longer_than_for_a_read(self):
        self.pushed(self.service(server=True), "slow", guide(5))
        changed = self.service(64, server=True)
        with mock.patch.object(engine_module, "build_embedder",
                               side_effect=lambda settings: time.sleep(1) or build_embedder(settings)):
            self.assertEqual(self.found(changed, {"id": "slow"}), ({"slow": {FIRST}}, {}))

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
