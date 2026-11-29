"""Chunks hold in the window; the heading path and the overlap follow the budget (ADR-016 §3.4)."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "memory"))
sys.path.insert(0, str(ROOT / "core"))

from cortex_memory.chunking import budget, chunk_section, heading_line   # noqa: E402
from cortex_memory.ids import point_id                                    # noqa: E402
from cortex_memory.testing import HashEmbedder                            # noqa: E402


class ChunkingTest(unittest.TestCase):
    def setUp(self):
        self.embedder = HashEmbedder(window=40, reserved=2)

    def test_a_short_section_is_one_chunk_with_its_heading(self):
        chunks = chunk_section(self.embedder, ("Guide", "Install"), "Run the script.")
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].embedded, "Guide > Install\n\nRun the script.")
        self.assertEqual(chunks[0].text, "Run the script.")

    def test_the_budget_is_the_window_less_reserved_and_heading(self):
        line = heading_line(self.embedder, ("A", "B"))
        room, overlap = budget(self.embedder, line)
        self.assertEqual(room, 40 - 2 - self.embedder.count(line + "\n\n"))
        self.assertEqual(overlap, room // 8)

    def test_a_long_heading_path_is_cut_to_half_the_budget(self):
        heading = tuple(f"title {i}" for i in range(30))
        line = heading_line(self.embedder, heading)
        self.assertLessEqual(self.embedder.count(line), (40 - 2) // 2)
        self.assertTrue(line.startswith("title 0"))

    def test_pieces_overlap_by_an_eighth_of_the_budget(self):
        text = " ".join(f"w{i}" for i in range(200))
        chunks = chunk_section(self.embedder, (), text)
        room, overlap = budget(self.embedder, "")
        first, second = chunks[0].text.split(), chunks[1].text.split()
        self.assertEqual(len(first), room)
        self.assertEqual(first[-overlap:], second[:overlap])

    def test_an_empty_section_is_its_heading(self):
        self.assertEqual([c.embedded for c in chunk_section(self.embedder, ("Only",), "  ")], ["Only"])


class IdsTest(unittest.TestCase):
    def test_ids_are_deterministic_and_tell_occurrences_apart(self):
        a = point_id("github.com/x/y", "main", "docs/a.md", ("T",), 0, 0)
        self.assertEqual(a, point_id("github.com/x/y", "main", "docs/a.md", ("T",), 0, 0))
        self.assertNotEqual(a, point_id("github.com/x/y", "main", "docs/a.md", ("T",), 1, 0))
        self.assertNotEqual(a, point_id("github.com/x/y", "local:/w", "docs/a.md", ("T",), 0, 0))
        self.assertEqual(len(a), 36)


if __name__ == "__main__":
    unittest.main()
