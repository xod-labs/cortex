"""The bench's three baselines (ADR-016 §3.9). A retriever maps `(query, k)` to its first k hits.

A hit is a set of sections: one for a retriever of sections, every section of a file for one
that finds files — the stem match. Recall folds hits to sections the same way for each.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath
from typing import Callable, Dict, FrozenSet, List, Mapping, Sequence

from .corpus import Key, Section

Hit = FrozenSet[Key]
Retriever = Callable[[str, int], List[Hit]]

_WORD = re.compile(r"\w+", re.UNICODE)


def tokens(text: str) -> List[str]:
    return _WORD.findall(text.lower())


class StemMatch:
    """What the runtime finds by name today: a file whose stem is a whole word of the query.

    The rule of `runtime/cortex_runtime/context.py`, applied to every file of the corpus: the
    file's stem, lowercased, matched as a whole word (`\\b…\\b`) in the lowercased query.
    Matching files come in path order; each is one hit holding all its sections.
    """

    name = "stem"

    def __init__(self, sections: Sequence[Section]):
        by_file: Dict[str, List[Key]] = defaultdict(list)
        for s in sections:
            by_file[s.path].append(s.key)
        self._files = sorted(by_file.items())

    def __call__(self, query: str, k: int) -> List[Hit]:
        q = query.lower()
        hits: List[Hit] = []
        for path, keys in self._files:
            stem = PurePosixPath(path).stem.lower()
            if re.search(rf"\b{re.escape(stem)}\b", q):
                hits.append(frozenset(keys))
                if len(hits) == k:
                    break
        return hits


class BM25:
    """Okapi BM25 over sections, standard library only: what a search does without a model.

    A section is indexed with its heading path in front of its text. Words are lowercased
    `\\w+` runs, no stemming, no stop words. Ties keep the corpus order.
    """

    name = "bm25"

    def __init__(self, sections: Sequence[Section], k1: float = 1.2, b: float = 0.75):
        self.k1, self.b = k1, b
        self._keys = [s.key for s in sections]
        self._tf: List[Counter] = []
        df: Counter = Counter()
        for s in sections:
            tf = Counter(tokens(" ".join(s.heading) + "\n" + s.text))
            self._tf.append(tf)
            df.update(tf.keys())
        self._len = [sum(tf.values()) for tf in self._tf]
        n = len(sections)
        self._avg = (sum(self._len) / n) if n else 0.0
        self._idf = {w: math.log(1 + (n - f + 0.5) / (f + 0.5)) for w, f in df.items()}
        self._postings: Dict[str, List[int]] = defaultdict(list)
        for i, tf in enumerate(self._tf):
            for w in tf:
                self._postings[w].append(i)

    def scores(self, query: str) -> Dict[int, float]:
        out: Dict[int, float] = defaultdict(float)
        for w in set(tokens(query)):
            idf = self._idf.get(w)
            if idf is None:
                continue
            for i in self._postings[w]:
                f = self._tf[i][w]
                norm = self.k1 * (1 - self.b + self.b * self._len[i] / self._avg)
                out[i] += idf * f * (self.k1 + 1) / (f + norm)
        return out

    def __call__(self, query: str, k: int) -> List[Hit]:
        ranked = sorted(self.scores(query).items(), key=lambda item: (-item[1], item[0]))
        return [frozenset([self._keys[i]]) for i, _ in ranked[:k]]


class Perfect:
    """Perfect retrieval: the gold sections, recall 1 by construction — the answers' upper bound."""

    name = "perfect"

    def __init__(self, gold: Mapping[str, Sequence[Key]]):
        self._gold = gold

    def __call__(self, query: str, k: int) -> List[Hit]:
        return [frozenset([key]) for key in list(self._gold.get(query, ()))[:k]]
