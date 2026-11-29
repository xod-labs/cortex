"""A section cut into chunks that hold in the embedder's window (ADR-016 §3.4).

Each chunk is embedded with its heading path in front of it, so that it reads alone. The budget of
a piece is the window, less what the model adds to every document — special tokens, its prefix,
the margin of an embedder with no tokenizer: ``Embedder.reserved`` — less the heading path. A
heading path longer than half that budget is cut to it; consecutive pieces overlap by an eighth of
the piece's budget, never of the window.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Sequence, Tuple

HEADING_SEPARATOR = " > "


@dataclass(frozen=True)
class Chunk:
    index: int                 # the chunk's index in its section, from 0
    text: str                  # the piece of the section's text
    embedded: str              # what the embedder reads: the heading path, then the piece


def heading_line(embedder, heading: Sequence[str]) -> str:
    """The heading path as it is embedded, cut to half the budget when it is longer."""
    if not heading:
        return ""
    line = HEADING_SEPARATOR.join(heading)
    half = (embedder.window - embedder.reserved) // 2
    if embedder.count(line) > half:
        pieces = embedder.split(line, budget=half, overlap=0)
        line = pieces[0] if pieces else ""
    return line


def budget(embedder, line: str) -> Tuple[int, int]:
    """The tokens a piece may hold beside ``line``, and the overlap between two pieces."""
    room = embedder.window - embedder.reserved
    if line:
        room -= embedder.count(line + "\n\n")
    if room <= 0:
        raise ValueError(f"{embedder.model_id}: a window of {embedder.window} tokens leaves no room for text")
    return room, room // 8


def chunk_section(embedder, heading: Sequence[str], text: str) -> List[Chunk]:
    """The chunks of one section, in order; a section with no text is one chunk, its heading.

    A tokenizer may count a joined text one token apart from its parts — a word's boundary
    marker at the join —: a chunk past the window has its section cut again, a token tighter.
    """
    line = heading_line(embedder, heading)
    room, overlap = budget(embedder, line)
    limit = embedder.window - embedder.reserved
    while True:
        pieces = embedder.split(text, budget=room, overlap=overlap) if text.strip() else [""]
        chunks = [Chunk(i, piece, f"{line}\n\n{piece}" if line and piece else (line or piece))
                  for i, piece in enumerate(pieces)]
        if room <= 1 or all(embedder.count(c.embedded) <= limit for c in chunks):
            return chunks
        room -= 1
