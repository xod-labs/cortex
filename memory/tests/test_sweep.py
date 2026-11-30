"""Phase 3's measurement: the decisions it takes, and a setup over qdrant with the test embedder."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "memory"))
sys.path.insert(0, str(ROOT / "core"))

from cortex_memory.bench import sweep                                  # noqa: E402
from cortex_memory.bench.gold import Question                          # noqa: E402
from cortex_memory.sections import split_sections                      # noqa: E402

KEY = ("docs/a.md", ("A",), 0)
OTHER = ("docs/b.md", ("B",), 0)


def question(qid, bucket, gold=(KEY,)):
    return Question(qid, bucket, f"{qid} question", f"{qid} paraphrase", tuple(gold), "")


class DecisionsTest(unittest.TestCase):
    def groups(self, n=30):
        ids = {b: [f"{b}{i}" for i in range(n)] for b in ("fr-fr", "en-en", "fr-en", "identifiers")}
        ids["all"] = [i for v in ids.values() for i in v]
        return ids

    def test_the_gate_wants_fr_en_and_no_loss_elsewhere(self):
        groups = self.groups()
        bm25 = {i: (0.0 if i.startswith("fr-en") else 0.9) for i in groups["all"]}
        good = {i: (0.8 if i.startswith("fr-en") else 0.85) for i in groups["all"]}
        self.assertTrue(sweep.gate(good, bm25, groups)["passes"])
        poor = {i: (0.8 if i.startswith("fr-en") else 0.5) for i in groups["all"]}
        self.assertFalse(sweep.gate(poor, bm25, groups)["passes"], "a clear loss on the same-language buckets fails")
        none = {i: 0.9 for i in groups["all"]}
        none.update({i: 0.0 for i in groups["fr-en"]})
        self.assertFalse(sweep.gate(none, bm25, groups)["passes"], "no gain on French questions on English text")

    def test_hybrid_must_win_the_identifiers(self):
        groups = self.groups()
        dense = {i: (0.4 if i.startswith("identifiers") else 0.7) for i in groups["all"]}
        hybrid = {i: (0.9 if i.startswith("identifiers") else 0.7) for i in groups["all"]}
        self.assertTrue(sweep.hybrid_verdict(hybrid, dense, groups)["passes"])
        self.assertFalse(sweep.hybrid_verdict(dense, dense, groups)["passes"])

    def test_the_cut_keeps_by_dense_or_by_sparse_rank_and_score(self):
        chunks = [[list(KEY[:1]) + [list(KEY[1]), 0], 0.9, None, None],
                  [list(OTHER[:1]) + [list(OTHER[1]), 0], 0.2, 1, 5.0]]
        self.assertEqual(sweep._kept(chunks, 0.5, 0, 0.0), [KEY])
        self.assertEqual(sweep._kept(chunks, 0.5, 3, 1.0), [KEY, OTHER])
        self.assertEqual(sweep._kept(chunks, 0.5, 3, 6.0), [KEY], "a sparse score below s is cut")
        self.assertEqual(sweep._kept(chunks, 0.95, 3, 0.0, relative=0.5), [OTHER],
                         "the relative cut keeps the first sparse hit: its ratio is 1")

    def test_the_curve_counts_empty_answers(self):
        raw = {"chunks": {"q1 question": [[["docs/a.md", ["A"], 0], 0.8, None, None]],
                          "q1 paraphrase": [[["docs/b.md", ["B"], 0], 0.4, None, None]],
                          "n1 question": [[["docs/b.md", ["B"], 0], 0.35, None, None]],
                          "n1 paraphrase": []}}
        qs = [question("q1", "en-en"), question("n1", "none", ())]
        row = next(r for r in sweep.cut_curve(raw, qs, rs=(0,)) if r["t"] == 0.5)
        self.assertEqual((row["recall"], row["empty_on_none"]), (0.5, 1.0))
        self.assertEqual(row["precision"], 1.0)


try:
    import qdrant_client  # noqa: F401
except ImportError:
    qdrant_client = None


@unittest.skipIf(qdrant_client is None, "qdrant-client is not installed")
class EngineTest(unittest.TestCase):
    def test_a_setup_folds_chunks_to_sections(self):
        from cortex_memory.bench.models import Engine, Setup, chunk_corpus
        from cortex_memory.testing import HashEmbedder, HashSparseEncoder
        embedder, sparse = HashEmbedder(dimension=32, window=16), HashSparseEncoder()
        text = "# Gate\n\n" + " ".join(f"the release gate checks version {i}." for i in range(20)) + \
               "\n\n# Team\n\nA team's folder holds roles and capabilities.\n"
        sections = split_sections("docs/x.md", text, "docs")
        chunked = chunk_corpus(embedder, sections)
        self.assertGreater(len(chunked.texts), len(sections), "a long section takes several chunks")
        chunked.dense = embedder.embed_documents(chunked.texts)
        engine = Engine(Setup("test", 16, "hash"), embedder, sparse, chunked,
                        sparse.encode_documents(chunked.texts))
        hits = engine("release gate version", 10)
        self.assertEqual(len(hits), len({tuple(h) for h in hits}), "each section once")
        self.assertEqual(next(iter(hits[0]))[1], ("Gate",))
        self.assertTrue(any(c[2] is not None for c in engine.ask("release gate version").chunks))
        engine.close()


if __name__ == "__main__":
    unittest.main()
