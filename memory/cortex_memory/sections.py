"""Markdown split into sections at its headings (ADR-016 §3.4).

A section is keyed by its file's path, its heading path and its occurrence — the index, from 0,
of that heading path among the file's sections — so that two sections of one title differ.
The text before a file's first heading is a section whose heading path is empty. A section's
hash is the SHA-256 of its text: an unchanged hash is never embedded again.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Dict, List, Tuple

Key = Tuple[str, Tuple[str, ...], int]          # path, heading path, occurrence

_HEADING = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")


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

    @property
    def hash(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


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
