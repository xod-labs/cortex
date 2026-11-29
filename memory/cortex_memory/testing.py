"""Deterministic stand-ins for a model, for the contract suite and CI (ADR-016 §3.2).

``HashEmbedder`` hashes a text's character trigrams into a fixed dimension; ``HashSparseEncoder``
hashes its words. Neither downloads anything, and both give the same vectors on every machine.
They are never offered to users.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from typing import List, Sequence, Tuple

from cortex_core.vectors import SparseVector

_TOKEN = re.compile(r"\w+|[^\w\s]", re.UNICODE)


def _hash(text: str, modulo: int) -> int:
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "big") % modulo


def tokens(text: str) -> List[re.Match]:
    return list(_TOKEN.finditer(text))


class HashEmbedder:
    """Character trigrams, hashed: a word tokenizer counts and splits, as a model's would."""

    def __init__(self, dimension: int = 64, window: int = 128, reserved: int = 2):
        self.model_id = f"test:hashed-trigrams-{dimension}-w{window}"
        self.dimension = dimension
        self.window = window
        self.reserved = reserved           # as [CLS] and [SEP]
        self.embedded = 0                  # texts embedded so far: what a test counts

    def count(self, text: str) -> int:
        return len(tokens(text))

    def split(self, text: str, *, budget: int, overlap: int) -> List[str]:
        if budget <= 0:
            raise ValueError("a piece's budget is a positive number of tokens")
        found = tokens(text)
        if len(found) <= budget:
            return [text.strip()] if text.strip() else []
        step = max(1, budget - overlap)
        pieces = []
        for start in range(0, len(found), step):
            window = found[start:start + budget]
            pieces.append(text[window[0].start():window[-1].end()])
            if start + budget >= len(found):
                break
        return pieces

    def _vector(self, text: str) -> Tuple[float, ...]:
        vector = [0.0] * self.dimension
        padded = f"  {text.lower()}  "
        for i in range(len(padded) - 2):
            gram = padded[i:i + 3]
            vector[_hash(gram, self.dimension)] += 1.0 if _hash("sign" + gram, 2) else -1.0
        norm = math.sqrt(sum(x * x for x in vector))
        return tuple(x / norm for x in vector) if norm else tuple(vector)

    def embed_documents(self, texts: Sequence[str]) -> List[Tuple[float, ...]]:
        self.embedded += len(texts)
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> Tuple[float, ...]:
        return self._vector(text)


class HashSparseEncoder:
    """Words, hashed, weighted by a saturated term frequency — BM25's document side."""

    model_id = "test:hashed-terms"

    def __init__(self, k1: float = 1.2):
        self.k1 = k1

    def _terms(self, text: str) -> Counter:
        return Counter(_hash(m.group().lower(), 2 ** 31) for m in tokens(text) if m.group().isalnum() or "_" in m.group())

    def encode_documents(self, texts: Sequence[str]) -> List[SparseVector]:
        out = []
        for text in texts:
            terms = sorted(self._terms(text).items())
            out.append(SparseVector(tuple(i for i, _ in terms),
                                    tuple(tf * (self.k1 + 1) / (tf + self.k1) for _, tf in terms)))
        return out

    def encode_query(self, text: str) -> SparseVector:
        terms = sorted(self._terms(text))
        return SparseVector(tuple(terms), tuple(1.0 for _ in terms))
