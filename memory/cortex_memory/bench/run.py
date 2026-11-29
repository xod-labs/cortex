"""Measuring retrievers on the gold set (ADR-016 §3.9).

Each question is asked in both its wordings; its value for a metric is the mean of the two, so
that a question and its paraphrase are resampled together. The numbers are deterministic; the
timings are reported beside them and never compared.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Sequence

from .gold import BUCKETS, NO_ANSWER, Question
from .metrics import mean_or_zero, recall_at, reciprocal_rank
from .retrievers import Retriever

DEPTH = 10                                    # the most hits any metric reads


@dataclass
class Scores:
    """One retriever's numbers: per question, the mean over its two wordings."""

    name: str
    recall5: Dict[str, float] = field(default_factory=dict)
    recall10: Dict[str, float] = field(default_factory=dict)
    mrr: Dict[str, float] = field(default_factory=dict)
    wording_gap: Dict[str, float] = field(default_factory=dict)   # recall@10, question − paraphrase
    empty_on_none: Dict[str, float] = field(default_factory=dict) # no hit, for a question with no answer
    query_ms: List[float] = field(default_factory=list)
    index_s: float = 0.0


def measure(name: str, retriever: Retriever, questions: Sequence[Question], index_s: float = 0.0) -> Scores:
    scores = Scores(name, index_s=index_s)
    for q in questions:
        r5, r10, rr, empty = [], [], [], []
        for wording in q.wordings:
            start = time.perf_counter()
            hits = retriever(wording, DEPTH)
            scores.query_ms.append((time.perf_counter() - start) * 1000)
            if q.bucket == NO_ANSWER:
                empty.append(1.0 if not hits else 0.0)
                continue
            gold = set(q.gold)
            r5.append(recall_at(hits, gold, 5))
            r10.append(recall_at(hits, gold, 10))
            rr.append(reciprocal_rank(hits, gold))
        if q.bucket == NO_ANSWER:
            scores.empty_on_none[q.id] = mean_or_zero(empty)
            continue
        scores.recall5[q.id] = mean_or_zero(r5)
        scores.recall10[q.id] = mean_or_zero(r10)
        scores.mrr[q.id] = mean_or_zero(rr)
        scores.wording_gap[q.id] = r10[0] - r10[1]
    return scores


def by_bucket(questions: Sequence[Question]) -> Dict[str, List[str]]:
    groups: Dict[str, List[str]] = {b: [] for b in BUCKETS}
    for q in questions:
        if q.bucket in groups:
            groups[q.bucket].append(q.id)
    groups["all"] = [i for b in BUCKETS for i in groups[b]]
    return groups


def summary(scores: Scores, groups: Mapping[str, Sequence[str]]) -> Dict[str, Dict[str, float]]:
    """The mean of each metric per bucket and over all the questions with an answer."""
    out: Dict[str, Dict[str, float]] = {}
    for group, ids in groups.items():
        out[group] = {
            "n": len(ids),
            "recall@5": mean_or_zero([scores.recall5[i] for i in ids]),
            "recall@10": mean_or_zero([scores.recall10[i] for i in ids]),
            "mrr": mean_or_zero([scores.mrr[i] for i in ids]),
            "wording_gap": mean_or_zero([abs(scores.wording_gap[i]) for i in ids]),
        }
    out["none"] = {"n": len(scores.empty_on_none),
                   "empty": mean_or_zero(list(scores.empty_on_none.values()))}
    return out
