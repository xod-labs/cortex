"""The contract every VectorStore and Embedder keeps (ADR-016 §3.2).

Parametrized over every backend: a new one is accepted when it passes this suite, nothing else.
The reference store, and qdrant in its three modes — in memory and embedded when `qdrant-client`
is installed, a server when `CORTEX_MEMORY_TEST_QDRANT_URL` names one. The folders of a service's index, one a collection.
"""

import math
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "memory"))
sys.path.insert(0, str(ROOT / "core"))

from cortex_core.vectors import (RRF_K, Filter, InMemoryVectorStore, Match, Point, Query,  # noqa: E402
                                 SparseVector, VectorStore, VectorStoreError, cosine, list_depth)
from cortex_memory.chunking import chunk_section                                         # noqa: E402
from cortex_memory.folders import Folders                                                # noqa: E402
from cortex_memory.testing import HashEmbedder, HashSparseEncoder                         # noqa: E402

try:
    import qdrant_client  # noqa: F401
    from cortex_memory.qdrant_store import QdrantVectorStore
except ImportError:                                   # the suite runs on the standard library too
    QdrantVectorStore = None


def _embedded():
    folder = tempfile.mkdtemp(prefix="cortex-qdrant-")
    store = QdrantVectorStore(path=os.path.join(folder, "index", "qdrant"))
    store._folder = folder
    return store


def _folders():
    folder = tempfile.mkdtemp(prefix="cortex-folders-")
    store = Folders(Path(folder, "index"))
    store._folder = folder
    return store


def _closed():
    """The same, whose every store is closed between two calls."""
    store = _folders()
    call = store._call
    store._call = lambda *args, **kwargs: (call(*args, **kwargs), store.rest(0.0))[0]
    return store


def _server():
    store = QdrantVectorStore(url=os.environ["CORTEX_MEMORY_TEST_QDRANT_URL"])
    for info in store.collections():
        store.drop_collection(info.name)
    for name in ("c", "empty"):
        store.drop_collection(name)
    return store


# Each backend: a name, and a factory giving an empty store.
BACKENDS = [("in-memory", InMemoryVectorStore)]
if QdrantVectorStore is not None:
    BACKENDS += [("qdrant-memory", lambda: QdrantVectorStore()), ("qdrant-embedded", _embedded)]
    BACKENDS += [("folders", _folders), ("folders-closed", _closed)]
    if os.environ.get("CORTEX_MEMORY_TEST_QDRANT_URL"):
        BACKENDS.append(("qdrant-server", _server))
# Each embedder with a tokenizer, for the window's contract.
EMBEDDERS = [("hash-128", lambda: HashEmbedder(window=128)), ("hash-512", lambda: HashEmbedder(window=512))]

EMBEDDER = HashEmbedder(dimension=32)
SPARSE = HashSparseEncoder()
TEXTS = {
    "a": "The release gate checks each distribution's version.",
    "b": "A team's folder holds roles, capabilities and workflows.",
    "c": "cortex sync reads the spec from the store.",
    "d": "Le dossier de l'équipe contient les rôles — et ✓ les capacités.",  # english-check:ignore — a Unicode payload, on purpose
    "e": "The release gate refuses a version PyPI already holds.",
}


def point(pid, text, **payload):
    return Point(pid, EMBEDDER.embed_query(text), SPARSE.encode_documents([text])[0],
                 {"text": text, "kind": "document", **payload})


class Contract:
    """Mixed into one TestCase per backend."""

    factory = None
    name = ""

    def setUp(self):
        self.store = self.factory()
        self.store.ensure_collection("c", model_id=EMBEDDER.model_id, dimension=EMBEDDER.dimension, sparse=True)
        self.store.upsert("c", [point(k, t, source="s1" if k < "d" else "s2", n=i, flag=i % 2 == 0)
                                for i, (k, t) in enumerate(sorted(TEXTS.items()))])

    def tearDown(self):
        if hasattr(self.store, "close"):
            self.store.close()
        if hasattr(self.store, "_folder"):
            shutil.rmtree(self.store._folder, ignore_errors=True)

    def query(self, text, sparse=True):
        return Query(EMBEDDER.embed_query(text), SPARSE.encode_query(text) if sparse else None)

    def test_is_a_vector_store(self):
        self.assertIsInstance(self.store, VectorStore)

    def test_upsert_is_idempotent(self):
        self.store.upsert("c", [point("a", TEXTS["a"], source="s1", n=0, flag=True)])
        self.assertEqual(self.store.count("c"), len(TEXTS))

    def test_upsert_replaces_the_payload(self):
        self.store.upsert("c", [point("a", TEXTS["a"], source="s9", n=0, flag=True)])
        self.assertEqual(self.store.count("c", Filter((Match("source", "s9"),))), 1)

    def test_dense_order_and_ties(self):
        self.store.upsert("c", [point("z", TEXTS["c"], source="s1"), point("y", TEXTS["c"], source="s1")])
        hits = self.store.search("c", self.query(TEXTS["c"], sparse=False), limit=3)
        self.assertEqual([h.id for h in hits], ["c", "y", "z"], "equal scores break ties by id")
        scores = [h.score for h in self.store.search("c", self.query("release", sparse=False), limit=5)]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_a_dense_query_scores_its_cosine(self):
        for hit in self.store.search("c", self.query("release gate", sparse=False), limit=5):
            self.assertEqual(hit.score, hit.dense_score)
            self.assertIsNone(hit.sparse_rank)
            self.assertIsNone(hit.sparse_score)

    def test_dense_score_is_the_cosine_on_every_hybrid_hit(self):
        q = self.query("release gate version")
        for hit in self.store.search("c", q, limit=5):
            expected = cosine(q.dense, EMBEDDER.embed_query(hit.payload["text"]))
            # Stores keep vectors as 32-bit floats: six places, never more.
            self.assertAlmostEqual(hit.dense_score, expected, places=6)

    def test_hybrid_fuses_by_reciprocal_rank(self):
        self.assertIn("hybrid", self.store.capabilities)
        q = self.query("release gate version")
        hits = self.store.search("c", q, limit=5)
        dense = [h.id for h in self.store.search("c", Query(q.dense), limit=list_depth(5))]
        for hit in hits:
            expected = 1 / (RRF_K + dense.index(hit.id) + 1) if hit.id in dense else 0.0
            if hit.sparse_rank is not None:
                expected += 1 / (RRF_K + hit.sparse_rank)
            self.assertAlmostEqual(hit.score, expected, places=12)

    def test_the_sparse_list_ranks_by_its_score(self):
        hits = [h for h in self.store.search("c", self.query("release gate version"), limit=5) if h.sparse_rank]
        self.assertTrue(hits, "words the corpus holds are found by the sparse list")
        ranked = sorted(hits, key=lambda h: h.sparse_rank)
        self.assertEqual([h.sparse_score for h in ranked], sorted((h.sparse_score for h in ranked), reverse=True))
        self.assertTrue(all(h.sparse_score > 0 for h in hits))

    def test_words_that_match_nothing_leave_the_sparse_list_empty(self):
        hits = self.store.search("c", self.query("zzqx wvuy"), limit=5)
        self.assertTrue(all(h.sparse_rank is None and h.sparse_score is None for h in hits))

    def test_each_filter_form(self):
        self.assertEqual(self.store.count("c", Filter((Match("source", "s2"),))), 2)
        self.assertEqual(self.store.count("c", Filter((Match("n", any_of=(0, 4)),))), 2)
        self.assertEqual(self.store.count("c", Filter((Match("flag", True),))), 3)
        both = Filter((Match("source", "s1"), Match("flag", True)))
        self.assertEqual({h.id for h in self.store.search("c", self.query("x"), limit=5, where=both)}, {"a", "c"})

    def test_a_boolean_never_matches_an_integer(self):
        self.assertEqual(self.store.count("c", Filter((Match("flag", 1),))), 0)
        self.assertEqual(self.store.count("c", Filter((Match("n", True),))), 0)

    def test_an_empty_string_is_a_value(self):
        self.store.upsert("c", [point("f", "empty spec version", source="s1", spec_version="")])
        self.assertEqual(self.store.count("c", Filter((Match("spec_version", ""),))), 1)

    def test_a_match_sets_value_or_any_of(self):
        with self.assertRaises(VectorStoreError):
            Match("x")
        with self.assertRaises(VectorStoreError):
            Match("x", value="a", any_of=("b",))

    def test_delete_by_id_and_by_filter(self):
        self.assertEqual(self.store.delete("c", ids=["a", "nope"]), 1)
        self.assertEqual(self.store.delete("c", where=Filter((Match("source", "s2"),))), 2)
        self.assertEqual(self.store.count("c"), 2)
        with self.assertRaises(VectorStoreError):
            self.store.delete("c")

    def test_ids_and_a_filter_delete_what_both_name(self):
        self.assertEqual(self.store.delete("c", ids=["a", "d"], where=Filter((Match("source", "s2"),))), 1)
        self.assertEqual({pid for pid, _ in self.store.points("c")}, {"a", "b", "c", "e"})

    def test_more_points_than_a_request_carries(self):
        many = [Point(f"m{i:03}", (1.0,) + (0.0,) * (EMBEDDER.dimension - 1), None, {"source": "many", "i": i})
                for i in range(600)]
        self.store.upsert("c", many)
        where = Filter((Match("source", "many"),))
        self.assertEqual([payload["i"] for _, payload in self.store.points("c", where)], list(range(600)))
        self.assertEqual(self.store.delete("c", where=where), 600)
        self.assertEqual(self.store.count("c"), len(TEXTS))

    def test_points_lists_ids_and_payloads(self):
        listed = dict(self.store.points("c", Filter((Match("source", "s2"),))))
        self.assertEqual(sorted(listed), ["d", "e"])
        self.assertEqual(listed["d"]["text"], TEXTS["d"])

    def test_read_fills_another_store_that_ranks_the_same(self):
        self.store.upsert("c", [Point("dense-only", tuple(3 * x for x in EMBEDDER.embed_query("a gate")), None, {"source": "s1"})])
        for name, factory in BACKENDS:
            if (name, self.name) == ("qdrant-server", "qdrant-server"):
                continue                                          # one server: its factory empties it
            with self.subTest(into=name):
                other = factory()
                try:
                    other.ensure_collection("copy", model_id=EMBEDDER.model_id, dimension=EMBEDDER.dimension, sparse=True)
                    other.upsert("copy", list(self.store.read("c")))
                    self.assertEqual(list(other.points("copy")), list(self.store.points("c")))
                    for text in ("release gate version", TEXTS["d"], "zzqx"):
                        for sparse in (True, False):
                            mine, copied = (s.search(c, self.query(text, sparse), limit=6) for s, c in
                                            ((self.store, "c"), (other, "copy")))
                            self.assertEqual({h.id: h.sparse_rank for h in mine}, {h.id: h.sparse_rank for h in copied})
                            for a, b in zip(mine, copied):                # position by position: two equal scores,
                                self.assertEqual(a.sparse_rank, b.sparse_rank)      # to a float's end, may swap
                                self.assertAlmostEqual(a.dense_score, b.dense_score, places=5)
                                self.assertAlmostEqual(a.sparse_score or 0, b.sparse_score or 0, places=4)
                finally:
                    if hasattr(other, "close"):
                        other.close()
                    if hasattr(other, "_folder"):
                        shutil.rmtree(other._folder, ignore_errors=True)

    def test_read_filters_and_goes_past_a_page(self):
        self.assertEqual({p.id for p in self.store.read("c", Filter((Match("source", "s2"),)))}, {"d", "e"})
        self.store.upsert("c", [Point(f"m{i:03}", (1.0,) + (0.0,) * (EMBEDDER.dimension - 1), None, {"source": "many"})
                                for i in range(600)])
        read = list(self.store.read("c", Filter((Match("source", "many"),))))
        self.assertEqual((len(read), len({p.id for p in read})), (600, 600))

    def test_a_model_mismatch_is_refused(self):
        with self.assertRaises(VectorStoreError):
            self.store.ensure_collection("c", model_id="other", dimension=EMBEDDER.dimension, sparse=True)
        with self.assertRaises(VectorStoreError):
            self.store.ensure_collection("c", model_id=EMBEDDER.model_id, dimension=8, sparse=True)
        with self.assertRaises(VectorStoreError):
            self.store.upsert("c", [Point("bad", (1.0,), None, {})])

    def test_unicode_payloads_survive(self):
        hit = self.store.search("c", self.query(TEXTS["d"], sparse=False), limit=1)[0]
        self.assertEqual(hit.payload["text"], TEXTS["d"])

    def test_an_empty_collection(self):
        self.store.ensure_collection("empty", model_id="m", dimension=3, sparse=False)
        self.assertEqual(self.store.search("empty", Query((1.0, 0.0, 0.0)), limit=5), [])
        self.assertEqual(self.store.count("empty"), 0)
        info = {c.name: c for c in self.store.collections()}
        self.assertEqual((info["empty"].points, info["c"].points), (0, len(TEXTS)))
        self.store.drop_collection("empty")
        self.assertNotIn("empty", {c.name for c in self.store.collections()})

    def test_a_missing_collection_is_said(self):
        with self.assertRaises(VectorStoreError):
            self.store.count("nope")


for _name, _factory in BACKENDS:
    globals()[f"ContractTest_{_name.replace('-', '_')}"] = type(
        f"ContractTest_{_name}", (Contract, unittest.TestCase), {"factory": staticmethod(_factory), "name": _name})


class ReferenceSparseScoreTest(unittest.TestCase):
    """The reference store's sparse score, against BM25's IDF computed apart, from the whole
    collection — what qdrant's IDF modifier computes at query time. Phase 3 checks qdrant's
    against a sparse search alone."""

    def test_sparse_score_is_idf_times_weight(self):
        store = InMemoryVectorStore()
        store.ensure_collection("c", model_id="m", dimension=2, sparse=True)
        store.upsert("c", [Point("a", (1.0, 0.0), SparseVector((1, 2), (2.0, 1.0)), {}),
                           Point("b", (0.0, 1.0), SparseVector((1,), (1.0,)), {}),
                           Point("c", (1.0, 1.0), SparseVector((3,), (1.0,)), {})])
        hits = store.search("c", Query((1.0, 0.0), SparseVector((1, 2), (1.0, 1.0))), limit=3)
        idf = lambda n: math.log((3 - n + 0.5) / (n + 0.5) + 1)              # noqa: E731
        scores = {h.id: h.sparse_score for h in hits}
        self.assertAlmostEqual(scores["a"], 2.0 * idf(2) + 1.0 * idf(1))
        self.assertAlmostEqual(scores["b"], 1.0 * idf(2))
        self.assertIsNone(scores["c"])


@unittest.skipUnless("qdrant-server" in dict(BACKENDS), "no qdrant server: CORTEX_MEMORY_TEST_QDRANT_URL names one")
class ServerIndexesTest(unittest.TestCase):
    def test_a_server_indexes_what_searches_filter_on(self):
        store = _server()
        store.ensure_collection("c", model_id="m", dimension=2, sparse=True)
        store.client.delete_payload_index("c", "source", wait=True)               # a creation cut short
        store.client.delete_payload_index("c", "ref", wait=True)
        self.assertEqual(set(store.client.get_collection("c").payload_schema), {"kind", "class"})
        store.ensure_collection("c", model_id="m", dimension=2, sparse=True)
        until = time.monotonic() + 10
        while len(store.client.get_collection("c").payload_schema) < 4 and time.monotonic() < until:
            time.sleep(0.05)                                                      # they are not waited for
        schema = store.client.get_collection("c").payload_schema
        self.assertEqual({field: found.data_type.value for field, found in schema.items()},
                         dict.fromkeys(("kind", "source", "ref", "class"), "keyword"))
        self.assertTrue(schema["source"].params.is_tenant)
        store.drop_collection("c")
        store.close()

    def test_two_processes_that_make_the_same_collection_at_once_both_have_it(self):
        stores = [_server(), QdrantVectorStore(url=os.environ["CORTEX_MEMORY_TEST_QDRANT_URL"])]
        both = threading.Barrier(2)

        def make(store, model):
            look, looked = store._read, []

            def read(name):                                                       # both look before either creates
                found = look(name)
                if not looked:
                    looked.append(name)
                    both.wait(10)
                return found
            with mock.patch.object(store, "_read", read):
                store.ensure_collection("c", model_id=model, dimension=2, sparse=True)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(make, stores, ("m", "m")))
            for number, store in enumerate(stores):
                store.upsert("c", [Point(str(number), (1.0, 0.0), None, {})])
            self.assertEqual([store.count("c") for store in stores], [2, 2])
            stores[0].drop_collection("c")
            made = [pool.submit(make, store, model) for store, model in zip(stores, ("m", "other"))]
            failed = [str(each.exception()) for each in made if each.exception()]
        self.assertEqual(len(failed), 1, "one of two models has the collection")
        self.assertIn("vectors of two models are never compared", failed[0])
        stores[0].drop_collection("c")
        for store in stores:
            store.close()


class QdrantSparseScore:
    """qdrant's sparse score: the reference's IDF formula, computed at query time from every point
    holding a sparse vector — filtered or not —, and the score a sparse search alone gives."""

    factory = None

    def setUp(self):
        self.store = self.factory()
        self.store.ensure_collection("c", model_id="m", dimension=2, sparse=True)
        self.store.upsert("c", [Point("a", (1.0, 0.0), SparseVector((1, 2), (2.0, 1.0)), {"s": "x"}),
                                Point("b", (0.0, 1.0), SparseVector((1,), (1.0,)), {"s": "y"}),
                                Point("c", (1.0, 1.0), SparseVector((3,), (1.0,)), {"s": "y"}),
                                Point("d", (1.0, 1.0), None, {"s": "y"})])
        self.query = Query((1.0, 0.0), SparseVector((1, 2), (1.0, 1.0)))

    def tearDown(self):
        self.store.close()
        if hasattr(self.store, "_folder"):
            shutil.rmtree(self.store._folder, ignore_errors=True)

    def test_the_idf_is_the_collection_s_at_query_time(self):
        idf = lambda n: math.log((3 - n + 0.5) / (n + 0.5) + 1)              # noqa: E731 — 3 points hold a sparse vector
        scores = {h.id: h.sparse_score for h in self.store.search("c", self.query, limit=4)}
        self.assertAlmostEqual(scores["a"], 2.0 * idf(2) + 1.0 * idf(1), places=5)
        self.assertAlmostEqual(scores["b"], 1.0 * idf(2), places=5)
        filtered = self.store.search("c", self.query, limit=4, where=Filter((Match("s", "x"),)))
        self.assertAlmostEqual(filtered[0].sparse_score, scores["a"], places=6, msg="a filter never changes the IDF")
        self.store.upsert("c", [Point("e", (0.0, 1.0), SparseVector((5,), (1.0,)), {"s": "y"})])
        again = {h.id: h.sparse_score for h in self.store.search("c", self.query, limit=5)}
        self.assertGreater(again["a"], scores["a"], "one more point moves the IDF: it is computed at query time")

    def test_the_score_is_a_sparse_search_s(self):
        response = self.store.client.query_points(
            "c", query=__import__("qdrant_client").models.SparseVector(indices=[1, 2], values=[1.0, 1.0]),
            using="sparse", limit=10, with_payload=True)
        alone = {p.payload.get("_cortex_id"): p.score for p in response.points}
        for hit in self.store.search("c", self.query, limit=4):
            if hit.sparse_rank is not None:
                self.assertEqual(hit.sparse_score, alone[hit.id])


for _name, _factory in BACKENDS:
    if _name.startswith("qdrant"):
        globals()[f"QdrantSparseScoreTest_{_name.replace('-', '_')}"] = type(
            f"QdrantSparseScoreTest_{_name}", (QdrantSparseScore, unittest.TestCase), {"factory": staticmethod(_factory)})


class EmbedderContractTest(unittest.TestCase):
    """For each embedder with a tokenizer, every text as embedded — heading path included — holds
    in its window, less what it reserves."""

    def test_every_chunk_holds_in_the_window(self):
        text = " ".join(f"word{i}, and more; text." for i in range(600))
        long_heading = tuple(f"Heading {i} with several words" for i in range(40))
        for name, make in EMBEDDERS:
            embedder = make()
            for heading in ((), ("Intro",), long_heading):
                with self.subTest(embedder=name, heading=len(heading)):
                    chunks = chunk_section(embedder, heading, text)
                    self.assertGreater(len(chunks), 1)
                    for chunk in chunks:
                        self.assertLessEqual(embedder.count(chunk.embedded), embedder.window - embedder.reserved)

    def test_count_leaves_special_tokens_out(self):
        for name, make in EMBEDDERS:
            embedder = make()
            with self.subTest(embedder=name):
                self.assertEqual(embedder.count(""), 0)
                self.assertGreater(embedder.reserved, 0)


if __name__ == "__main__":
    unittest.main()
