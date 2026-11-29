"""The bench's corpus: markdown files split into sections at their headings (ADR-016 §3.4, §3.9).

A section is keyed by its file's path, its heading path and its occurrence — the index, from 0,
of that heading path among the file's sections — so that two sections of one title differ.
The text before a file's first heading is a section whose heading path is empty.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

Key = Tuple[str, Tuple[str, ...], int]          # path, heading path, occurrence

_HEADING = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")

# The sources of §3.4, as a project of this repository reads them: the cascade — every
# `agents/` folder, and the context files — and the docs roots — `docs/`, and the French corpus
# committed for the bench.
FRENCH_CORPUS = "memory/bench/corpus/fr"
DOCS_ROOTS = ("docs", FRENCH_CORPUS)
CONTEXT_FILES = ("project-overview.md", "project-context.md")
# The bench's own results are left out: they change with every measurement, and would move the
# numbers they record.
EXCLUDED = ("docs/memory/",)


@dataclass(frozen=True)
class Section:
    path: str
    heading: Tuple[str, ...]
    occurrence: int
    text: str
    cls: str                                   # "cascade" or "docs"

    @property
    def key(self) -> Key:
        return (self.path, self.heading, self.occurrence)


def split_sections(path: str, text: str, cls: str = "docs") -> List[Section]:
    """Split a markdown file at its ATX headings; a heading inside a code fence is text."""
    sections: List[Section] = []
    seen: Dict[Tuple[str, ...], int] = {}
    stack: List[Tuple[int, str]] = []
    heading: Tuple[str, ...] = ()
    lines: List[str] = []
    fence = None

    def flush() -> None:
        body = "\n".join(lines).strip()
        if not body and not heading:
            return
        occurrence = seen.get(heading, 0)
        seen[heading] = occurrence + 1
        sections.append(Section(path, heading, occurrence, body, cls))

    for line in text.splitlines():
        fenced = _FENCE.match(line)
        if fenced:
            marker = fenced.group(1)
            if fence is None:
                fence = marker[0] * len(marker)
            elif marker.startswith(fence):
                fence = None
            lines.append(line)
            continue
        match = None if fence else _HEADING.match(line)
        if not match:
            lines.append(line)
            continue
        flush()
        level, title = len(match.group(1)), match.group(2).strip()
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        heading = tuple(t for _, t in stack)
        lines = []
    flush()
    return sections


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
