"""The bench of ADR-016 §3.9: its corpus, its metrics, its baselines, and the gold set's rules."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cortex_memory.bench import answers                                         # noqa: E402
from cortex_memory.bench.corpus import load_corpus, split_sections               # noqa: E402
from cortex_memory.bench.gold import Question, check_gold, load_gold            # noqa: E402
from cortex_memory.bench.metrics import (paired_bootstrap, power, recall_at,    # noqa: E402
                                         reciprocal_rank)
from cortex_memory.bench.retrievers import BM25, Perfect, StemMatch             # noqa: E402
from cortex_memory.bench.run import measure, summary, by_bucket                 # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


class SplitTest(unittest.TestCase):
    def test_heading_path_and_occurrence(self):
        text = "intro\n# A\none\n## B\ntwo\n## B\nthree\n# C\n## B\nfour\n"
        keys = [s.key for s in split_sections("f.md", text)]
        self.assertEqual(keys, [
            ("f.md", (), 0), ("f.md", ("A",), 0), ("f.md", ("A", "B"), 0),
            ("f.md", ("A", "B"), 1), ("f.md", ("C",), 0), ("f.md", ("C", "B"), 0)])

    def test_a_heading_in_a_fence_is_text(self):
        text = "# A\n```bash\n# not a heading\n```\n~~~\n## nor this\n~~~\n# B\n"
        sections = split_sections("f.md", text)
        self.assertEqual([s.heading for s in sections], [("A",), ("B",)])
        self.assertIn("# not a heading", sections[0].text)

    def test_closing_hashes_are_dropped(self):
        self.assertEqual(split_sections("f.md", "## Title ##\nx")[0].heading, ("Title",))


class MetricsTest(unittest.TestCase):
    def test_recall_counts_distinct_sections_once(self):
        a, b = ("f", ("A",), 0), ("f", ("B",), 0)
        hits = [frozenset([a]), frozenset([a]), frozenset([("g", (), 0)])]
        self.assertEqual(recall_at(hits, {a, b}, 10), 0.5)

    def test_a_file_hit_counts_as_all_its_sections(self):
        a, b = ("f", ("A",), 0), ("f", ("B",), 0)
        self.assertEqual(recall_at([frozenset([a, b])], {a, b}, 1), 1.0)
        self.assertEqual(reciprocal_rank([frozenset([("g", (), 0)]), frozenset([a, b])], {b}), 0.5)

    def test_recall_needs_an_answer(self):
        with self.assertRaises(ValueError):
            recall_at([], set(), 5)

    def test_bootstrap_is_deterministic_and_holds_the_mean(self):
        a = [0, 1, 0, 1, 1, 0, 0, 1] * 4
        b = [1, 1, 0, 1, 1, 1, 0, 1] * 4
        first = paired_bootstrap(a, b, resamples=2000, seed=3)
        self.assertEqual(first, paired_bootstrap(a, b, resamples=2000, seed=3))
        diff, low, high = first
        self.assertAlmostEqual(diff, 0.25)
        self.assertLess(low, diff)
        self.assertGreater(high, diff)
        self.assertGreater(low, 0)

    def test_power_grows_with_the_effect(self):
        small = power(30, 0.5, 0.05, trials=60, resamples=300)
        large = power(30, 0.5, 0.40, trials=60, resamples=300)
        self.assertLess(small, large)
        self.assertGreater(large, 0.8)


class RetrieversTest(unittest.TestCase):
    def setUp(self):
        self.sections = split_sections("docs/postgresql.md", "# Postgres\nthe database of record\n") + \
            split_sections("docs/theme.md", "# Themes\na theme sets the tone\n## Disable\ntheme none disables it\n")

    def test_stem_match_is_a_whole_word_of_the_query(self):
        stem = StemMatch(self.sections)
        self.assertEqual(len(stem("which postgresql settings?", 10)), 1)
        self.assertEqual(stem("postgres settings?", 10), [])
        self.assertEqual(stem("themes", 10), [])               # the stem is `theme`, not `themes`

    def test_bm25_ranks_the_matching_section_first(self):
        hits = BM25(self.sections)("how to disable the theme", 3)
        self.assertEqual(next(iter(hits[0])), ("docs/theme.md", ("Themes", "Disable"), 0))

    def test_bm25_returns_nothing_for_unknown_words(self):
        self.assertEqual(BM25(self.sections)("kafka zookeeper", 5), [])

    def test_perfect_returns_the_gold(self):
        key = ("docs/theme.md", ("Themes",), 0)
        self.assertEqual(Perfect({"q": [key]})("q", 5), [frozenset([key])])


class GoldTest(unittest.TestCase):
    def test_the_gold_set_holds_its_rules(self):
        sections = load_corpus(ROOT)
        questions = load_gold(ROOT / "memory" / "bench" / "gold.jsonl")
        self.assertEqual(check_gold(questions, sections), [])

    def test_check_names_a_missing_section_and_a_rewritten_answer(self):
        sections = split_sections("docs/a.md", "# A\ntext\n") + split_sections(
            "memory/bench/corpus/fr/a.md", "<!-- rewrite-of: docs/a.md -->\nintro\n# A\nrewritten\n")
        questions = [
            Question("q1", "fr-en", "What?", "What, then?", (("docs/a.md", ("A",), 0),), "x"),
            Question("q2", "en-en", "Which?", "Which, then?", (("docs/b.md", ("B",), 0),), "x"),
            Question("q3", "none", "Nothing?", "Nothing then?", (), ""),
        ]
        errors = check_gold(questions, sections)
        self.assertTrue(any("q1:" in e and "French rewrite" in e for e in errors))
        self.assertTrue(any("q2:" in e and "no section docs/b.md" in e for e in errors))
        self.assertFalse(any(e.startswith("q3:") for e in errors))

    def test_load_reads_the_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gold.jsonl"
            path.write_text(json.dumps({"id": "q1", "bucket": "en-en", "question": "a", "paraphrase": "b",
                                        "gold": [{"path": "p", "heading": ["H"], "occurrence": 1}],
                                        "answer": "c"}) + "\n", encoding="utf-8")
            self.assertEqual(load_gold(path)[0].gold, (("p", ("H",), 1),))


class RunTest(unittest.TestCase):
    def test_measure_averages_the_two_wordings(self):
        key = ("f", ("A",), 0)
        q = Question("q1", "en-en", "alpha", "beta", (key,), "x")
        retriever = lambda query, k: [frozenset([key])] if query == "alpha" else []
        scores = measure("r", retriever, [q])
        self.assertEqual(scores.recall10["q1"], 0.5)
        self.assertEqual(scores.wording_gap["q1"], 1.0)
        self.assertEqual(summary(scores, by_bucket([q]))["en-en"]["recall@10"], 0.5)

    def test_a_question_with_no_answer_counts_when_left_empty(self):
        q = Question("q1", "none", "alpha", "beta", (), "")
        scores = measure("r", lambda query, k: [], [q])
        self.assertEqual(scores.empty_on_none["q1"], 1.0)
        self.assertNotIn("q1", scores.recall10)


class AnswersTest(unittest.TestCase):
    def test_settings_need_every_variable_and_the_key(self):
        with self.assertRaises(SystemExit):
            answers.Settings.from_env({})
        env = {"CORTEX_MEMORY_BENCH_URL": "https://x", "CORTEX_MEMORY_BENCH_KEY_ENV": "K",
               "CORTEX_MEMORY_BENCH_ANSWERER": "a", "CORTEX_MEMORY_BENCH_JUDGE": "j"}
        with self.assertRaises(SystemExit):
            answers.Settings.from_env(env)
        self.assertEqual(answers.Settings.from_env({**env, "K": "secret"}).key, "secret")

    def test_the_judge_keeps_the_median_of_three_runs(self):
        replies = iter(["4", "1", "3"])
        q = Question("q1", "en-en", "a", "b", (), "ref")
        self.assertEqual(answers.judge_score(lambda m, s, u: next(replies), "j", "rubric", q, "ans"), 3)

    def test_three_conditions_per_question(self):
        key = ("f", ("A",), 0)
        sections = split_sections("f", "# A\nthe text\n")
        q = Question("q1", "en-en", "a", "b", (key,), "ref")
        calls = []

        def chat(model, system, user):
            calls.append((model, user))
            return "4"
        settings = answers.Settings("https://x", "k", "answerer", "judge")
        result = answers.run_answers([q], sections, lambda query, k: [frozenset([key])], "rubric", settings, chat)
        self.assertEqual(result, {"q1": {"none": 4, "gold": 4, "retrieved": 4}})
        self.assertEqual(sum(model == "answerer" for model, _ in calls), 3)
        self.assertEqual(sum(model == "judge" for model, _ in calls), 9)


if __name__ == "__main__":
    unittest.main()
