"""The bench's corpus: the files a project of this repository indexes, split into sections (ADR-016 §3.4, §3.9).

A section is keyed by its file's path, its heading path and its occurrence — the index, from 0,
of that heading path among the file's sections — so that two sections of one title differ.
The text before a file's first heading is a section whose heading path is empty.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

from ..sections import Key, Section, split_sections  # noqa: F401 — the bench's names

# The sources of §3.4, as a project of this repository reads them: the cascade — every
# `agents/` folder, and the context files — and the docs roots — `docs/`, and the French corpus
# committed for the bench.
FRENCH_CORPUS = "memory/bench/corpus/fr"
DOCS_ROOTS = ("docs", FRENCH_CORPUS)
CONTEXT_FILES = ("project-overview.md", "project-context.md")
# The bench's own results are left out: they change with every measurement, and would move the
# numbers they record.
EXCLUDED = ("docs/memory/",)


def _markdown(root: Path, folder: str) -> Iterable[str]:
    base = root / folder
    if not base.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames.sort()
        for name in sorted(filenames):
            if name.endswith((".md", ".mdx")):
                yield (Path(dirpath) / name).relative_to(root).as_posix()


def corpus_paths(root: Path) -> List[Tuple[str, str]]:
    """Every file of the corpus with its class, in a stable order; a file is in one class."""
    found: Dict[str, str] = {}
    for rel in _markdown(root, "agents"):
        found[rel] = "cascade"
    for name in CONTEXT_FILES:
        if (root / name).is_file():
            found[name] = "cascade"
    for folder in DOCS_ROOTS:
        for rel in _markdown(root, folder):
            if not rel.startswith(EXCLUDED):
                found.setdefault(rel, "docs")
    return sorted(found.items())


def load_corpus(root: Path) -> List[Section]:
    sections: List[Section] = []
    for rel, cls in corpus_paths(root):
        text = (root / rel).read_text(encoding="utf-8")
        sections.extend(split_sections(rel, text, cls))
    return sections
