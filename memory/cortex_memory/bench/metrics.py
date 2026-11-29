"""Recall, MRR, the paired bootstrap and the sizing simulation of ADR-016 §3.9.

Everything here is deterministic: a bootstrap or a simulation takes a seed, and the same seed
gives the same numbers.
"""

from __future__ import annotations

import random
from statistics import mean
from typing import Iterable, List, Sequence, Set, Tuple

from .corpus import Key

Hits = Sequence[Iterable[Key]]


def recall_at(hits: Hits, gold: Set[Key], k: int) -> float:
    """The share of distinct gold sections among the sections the first k hits hold."""
    if not gold:
        raise ValueError("recall needs a question with an answer")
    found: Set[Key] = set()
    for hit in list(hits)[:k]:
        found.update(hit)
    return len(found & gold) / len(gold)


def reciprocal_rank(hits: Hits, gold: Set[Key]) -> float:
    for rank, hit in enumerate(hits, start=1):
        if gold & set(hit):
            return 1.0 / rank
    return 0.0


def paired_bootstrap(a: Sequence[float], b: Sequence[float], *, resamples: int = 10_000,
                     seed: int = 16, level: float = 0.95) -> Tuple[float, float, float]:
    """The mean of `b - a` and its percentile interval, resampling questions with replacement.

    `a` and `b` hold one value per question — a question and its paraphrase already averaged,
    so that they are resampled together.
    """
    if len(a) != len(b) or not a:
        raise ValueError("a paired bootstrap needs two equal, non-empty series")
    diffs = [y - x for x, y in zip(a, b)]
    n = len(diffs)
    rng = random.Random(seed)
    means = sorted(sum(rng.choices(diffs, k=n)) / n for _ in range(resamples))
    tail = (1 - level) / 2
    low = means[int(tail * resamples)]
    high = means[min(resamples - 1, int((1 - tail) * resamples))]
    return mean(diffs), low, high


def _pair(rng: random.Random, p: float, q: float, coupling: float) -> Tuple[int, int]:
    """One question's outcome for two setups of true recalls p and q.

    With probability `coupling` both read one draw — the setups agree as far as their recalls
    allow; otherwise they draw apart. Real setups sit between the two.
    """
    if rng.random() < coupling:
        u = rng.random()
        return int(u < p), int(u < q)
    return int(rng.random() < p), int(rng.random() < q)


def power(n: int, p: float, delta: float, *, margin: float = 0.0, coupling: float = 0.5,
          trials: int = 300, resamples: int = 1_000, seed: int = 16) -> float:
    """The share of simulated benches whose bootstrap lower bound clears `margin`.

    The baseline's recall is `p`, the setup's `p + delta`, capped to [0, 1].
    """
    q = min(1.0, max(0.0, p + delta))
    rng = random.Random(seed)
    passed = 0
    for t in range(trials):
        pairs = [_pair(rng, p, q, coupling) for _ in range(n)]
        _, low, _ = paired_bootstrap([x for x, _ in pairs], [y for _, y in pairs],
                                     resamples=resamples, seed=seed + t + 1)
        passed += low > margin
    return passed / trials


def size_for(p: float, delta: float, *, margin: float = 0.0, target: float = 0.8,
             floor: int = 25, ceiling: int = 200, step: int = 5, **kwargs) -> Tuple[int, float]:
    """The smallest n, from `floor` by `step`, whose power reaches `target`; else the ceiling's."""
    n = floor
    while True:
        achieved = power(n, p, delta, margin=margin, **kwargs)
        if achieved >= target or n >= ceiling:
            return n, achieved
        n += step


def mean_or_zero(values: List[float]) -> float:
    return mean(values) if values else 0.0
