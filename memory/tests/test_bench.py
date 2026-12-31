"""The bench of ADR-016 §3.9: its corpus, its metrics, its baselines, and the gold set's rules."""

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cortex_memory.bench import __main__ as command, answers, metrics            # noqa: E402
from cortex_memory.bench.corpus import load_corpus, split_sections               # noqa: E402
from cortex_memory.bench.gold import Question, check_gold, check_holdout, load_gold            # noqa: E402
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

    def test_a_heading_is_read_in_the_time_of_its_length(self):
        for line, heading in (("## B ## ", "B"), ("# C #", "C"), ("# a # #", "a #"), ("# ###", ""), ("#\t D\t#", "D"),
                              ("# a" + " " * 100_000 + "x", "a" + " " * 100_000 + "x")):
            began = time.monotonic()
            self.assertEqual(split_sections("f.md", line + "\ntext\n")[0].heading, (heading,))
            self.assertLess(time.monotonic() - began, 5)

    def test_a_heading_in_a_fence_is_text(self):
        text = "# A\n```bash\n# not a heading\n```\n~~~\n## nor this\n~~~\n# B\n"
        sections = split_sections("f.md", text)
        self.assertEqual([s.heading for s in sections], [("A",), ("B",)])
        self.assertIn("# not a heading", sections[0].text)

    def test_a_fence_that_names_a_language_closes_none(self):
        text = "# A\n````\n```\n````python\n# not a heading\n````  \n# B\n"
        self.assertEqual([s.heading for s in split_sections("f.md", text)], [("A",), ("B",)])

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


    def test_a_bucket_s_size_is_the_smallest_whose_power_reaches_the_target(self):
        reached = {25: 0.5, 30: 0.79, 35: 0.8, 40: 0.9}
        with mock.patch.object(metrics, "power", side_effect=lambda n, *a, **k: reached[n]):
            self.assertEqual(metrics.size_for(0.5, 0.2), (35, 0.8))
            self.assertEqual(metrics.size_for(0.5, 0.2, floor=30, step=10), (40, 0.9))
            self.assertEqual(metrics.size_for(0.5, 0.2, ceiling=30), (30, 0.79), "the ceiling's, when none reaches it")

    def test_each_test_of_the_gate_is_sized_on_its_bucket(self):
        questions = [Question(f"{b}{n}", b, f"{b}{n}", f"{b}{n}'", (("f", (), 0),), "x")
                     for b in ("fr-fr", "en-en", "fr-en", "identifiers") for n in range(4)]
        recall = {"fr-en": 0.0, "identifiers": 0.5, "fr-fr": 1.0, "en-en": 0.8}
        found = measure("bm25", lambda query, k: [], questions)
        found.recall10.update({q.id: recall[q.bucket] for q in questions})
        asked = []

        def size_for(p, delta, **kwargs):
            asked.append((round(p, 3), delta, kwargs))
            return 51, 0.9
        with mock.patch.object(command, "size_for", side_effect=size_for):
            rows = command.sizes({"bm25": found}, questions)
        self.assertEqual(asked, [(0.0, 0.2, {"margin": 0.0, "target": 0.8}), (0.5, 0.2, {"margin": 0.0, "target": 0.8}),
                                 (0.9, 0.0, {"margin": -0.15, "target": 0.8, "floor": 50, "step": 10})])
        self.assertEqual([(r["bucket"], r["n"], r.get("per_bucket")) for r in rows],
                         [("fr-en", 51, None), ("identifiers", 51, None), ("fr-fr, en-en", 51, 26)])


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

    def test_the_held_out_questions_hold_theirs(self):
        sections = load_corpus(ROOT)
        gold = load_gold(ROOT / "memory" / "bench" / "gold.jsonl")
        held = load_gold(ROOT / "memory" / "bench" / "holdout.jsonl")
        self.assertGreaterEqual(len(held), 100)
        self.assertEqual(check_holdout(held, gold, sections), [])
        self.assertEqual(len(check_holdout([gold[0]], gold, sections)), 2, "a question the gold set asks")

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

    EN, FR, FREE = ("docs/a.md", ("A",), 0), ("memory/bench/corpus/fr/a.md", ("A",), 0), ("docs/b.md", ("B",), 0)

    def valid(self):
        """A gold set at its floors, and the sections it names: docs/a.md has a French rewrite."""
        sections = split_sections("docs/a.md", "# A\ntext\n") + split_sections("docs/b.md", "# B\ntext\n") + \
            split_sections(self.FR[0], "<!-- rewrite-of: docs/a.md -->\nintro\n# A\nrewritten\n")
        gold = {"fr-fr": self.FR, "en-en": self.EN, "fr-en": self.FREE, "identifiers": self.EN}
        return sections, [Question(f"{b}-{n}", b, f"{b} {n}?", f"{b} {n}, then?", (key,), "x")
                          for b, key in gold.items() for n in range(25)]

    def test_each_rule_refuses_what_breaks_it(self):
        sections, questions = self.valid()
        self.assertEqual(check_gold(questions, sections), [])
        by_id = {q.id: q for q in questions}
        cases = [
            ("en-en-1", {"id": "en-en-0"}, "the id is used twice"),
            ("en-en-1", {"paraphrase": " "}, "a wording is empty"),
            ("en-en-1", {"question": "en-en 0?"}, "the wording 'en-en 0?' is used twice"),
            ("en-en-1", {"paraphrase": "en-en 1?"}, "the wording 'en-en 1?' is used twice"),
            ("en-en-1", {"gold": ()}, "no gold section"),
            ("en-en-1", {"answer": " "}, "no reference answer"),
            ("en-en-1", {"gold": (("docs/a.md", ("A",), 1),)}, "no section docs/a.md A #1"),
            ("en-en-1", {"gold": (self.FR,)}, "a question on English text names the French corpus"),
            ("fr-en-1", {"gold": (self.FR,)}, "a question on English text names the French corpus"),
            ("fr-en-1", {"gold": (self.EN,)}, "docs/a.md has a French rewrite: no cross-language answer there"),
            ("fr-fr-1", {"gold": (self.EN,)}, "a French question on French text names English text"),
        ]
        for qid, change, message in cases:
            with self.subTest(message=message, qid=qid):
                broken = replace(by_id[qid], **change)
                self.assertEqual(check_gold([broken if q.id == qid else q for q in questions], sections),
                                 [f"{broken.id}: {message}"])
        extra = Question("x", "none", "x?", "x, then?", (self.EN,), "")
        self.assertEqual(check_gold([*questions, extra], sections), ["x: a question with no answer names gold sections"])
        self.assertEqual(check_gold([*questions, replace(extra, bucket="de-de")], sections), ["x: unknown bucket 'de-de'"])
        self.assertEqual(check_gold(questions[1:], sections), [
            "99 questions with an answer, fewer than 100", "bucket fr-fr: 24 questions, fewer than 25"])

    def test_check_exits_1_on_an_error(self):
        sections, questions = self.valid()
        for given, code in ((questions, 0), (questions[1:], 1)):
            with self.subTest(code=code), mock.patch.object(command, "_load", return_value=(sections, given)), \
                    mock.patch.object(command, "load_gold", return_value=[]), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(command.main(["check"]), code)
                self.assertEqual("fewer than 25" in errors.getvalue(), bool(code))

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
        self.assertEqual(answers.Settings.from_env({**env, "K": "secret\n"}).key, "secret")
        with self.assertRaises(SystemExit) as refused:
            answers.Settings.from_env({**env, "K": "secret\nsecond line"})
        self.assertIn("$K", str(refused.exception))
        self.assertNotIn("secret", str(refused.exception))
        for url in ("https://x/?key=secret", "https://me:secret@x", "x:8080", "http://[::1", "https://x:secret"):
            with self.subTest(url=url), self.assertRaises(SystemExit) as refused:
                answers.Settings.from_env({**env, "K": "k", "CORTEX_MEMORY_BENCH_URL": url})
            self.assertIn("CORTEX_MEMORY_BENCH_URL is http(s)://", str(refused.exception))
            self.assertNotIn("secret", str(refused.exception))

    def test_the_key_goes_to_the_endpoint_alone(self):
        seen, elsewhere = [], []

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                elsewhere.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                model = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["model"]
                seen.append(self.headers.get("Authorization"))
                body = b'{"choices": [{"message": {"content": "4"}}]}' if model == "judge" else b"<html>"
                self.send_response({"moved": 302, "refused": 401}.get(model, 200))
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "no_proxy": "", "NO_PROXY": ""}):
            chat = answers.http_chat(answers.Settings(f"http://127.0.0.1:{server.server_address[1]}", "SECRET", "a", "judge"))
        self.assertEqual(chat("judge", "s", "u"), "4")
        for model, said in (("moved", "302"), ("refused", "401"), ("html", "JSONDecodeError")):
            with self.subTest(model=model), self.assertRaises(SystemExit) as failed:
                chat(model, "s", "u")
            self.assertIn(said, str(failed.exception))
        self.assertEqual((seen, elsewhere), (["Bearer SECRET"] * 4, []))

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


class DroppedTest(unittest.TestCase):
    def test_the_memory_of_the_process_is_read_on_each_system(self):
        from cortex_memory.bench import dropped
        before = dropped.resident()
        held = bytearray(os.urandom(1024)) * (64 * 1024)
        self.assertGreater(dropped.resident() - before, 0.8 * len(held))
        self.assertEqual(dropped.kept(100, 1100, 350), 25)


if __name__ == "__main__":
    unittest.main()
