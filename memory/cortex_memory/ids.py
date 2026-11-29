"""A point's id: a UUID v5 of where its text comes from (ADR-016 §3.4).

The same section keeps its ids across runs, and on a server across clones: source, ref, path,
heading path, occurrence and the chunk's index name it, nothing else.
"""

from __future__ import annotations

import json
import uuid
from typing import Sequence

NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://github.com/xod-labs/cortex/memory/documents")


def point_id(source: str, ref: str, path: str, heading: Sequence[str], occurrence: int, chunk: int) -> str:
    name = json.dumps([source, ref, path, list(heading), occurrence, chunk], ensure_ascii=False, separators=(",", ":"))
    return str(uuid.uuid5(NAMESPACE, name))
