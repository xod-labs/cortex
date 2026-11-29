"""The gold set, `memory/bench/gold.jsonl` (ADR-016 §3.9): one question per line.

    {"id": "q001", "bucket": "en-en", "question": "...", "paraphrase": "...",
     "gold": [{"path": "docs/...", "heading": ["Title", "Sub"], "occurrence": 0}],
     "answer": "a reference answer of a few lines"}

Buckets: `fr-fr`, `en-en`, `fr-en`, `identifiers`, and `none` for questions whose answer the
corpus does not hold — outside the buckets, left out of recall.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Sequence, Set, Tuple

from .corpus import FRENCH_CORPUS, Key, Section

BUCKETS = ("fr-fr", "en-en", "fr-en", "identifiers")
NO_ANSWER = "none"
MIN_PER_BUCKET = 25
MIN_QUESTIONS = 100


@dataclass(frozen=True)
class Question:
    id: str
    bucket: str
    question: str
    paraphrase: str
    gold: Tuple[Key, ...]
    answer: str

    @property
    def wordings(self) -> Tuple[str, str]:
        return (self.question, self.paraphrase)


def load_gold(path: Path) -> List[Question]:
    questions = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        raw = json.loads(line)
        gold = tuple((g["path"], tuple(g["heading"]), int(g["occurrence"])) for g in raw["gold"])
        questions.append(Question(raw["id"], raw["bucket"], raw["question"], raw["paraphrase"],
                                  gold, raw.get("answer", "")))
    return questions


def check_gold(questions: Sequence[Question], sections: Sequence[Section]) -> List[str]:
    """Every rule the gold set must hold; an empty list when it holds them all."""
    errors: List[str] = []
    keys: Set[Key] = {s.key for s in sections}
    ids: Set[str] = set()
    wordings: Set[str] = set()
    counts: Dict[str, int] = {b: 0 for b in BUCKETS}
    french_sources = {s.path for s in sections if s.path.startswith(FRENCH_CORPUS + "/")}
    rewritten = _rewritten(sections, french_sources)
    for q in questions:
        where = f"{q.id}:"
        if q.id in ids:
            errors.append(f"{where} the id is used twice")
        ids.add(q.id)
        for wording in q.wordings:
            if not wording.strip():
                errors.append(f"{where} a wording is empty")
            elif wording in wordings:
                errors.append(f"{where} the wording {wording!r} is used twice")
            wordings.add(wording)
        if q.bucket == NO_ANSWER:
            if q.gold:
                errors.append(f"{where} a question with no answer names gold sections")
            continue
        if q.bucket not in BUCKETS:
            errors.append(f"{where} unknown bucket {q.bucket!r}")
            continue
        counts[q.bucket] += 1
        if not q.gold:
            errors.append(f"{where} no gold section")
        if not q.answer.strip():
            errors.append(f"{where} no reference answer")
        for key in q.gold:
            if key not in keys:
                errors.append(f"{where} no section {key[0]} {' > '.join(key[1])} #{key[2]}")
            french = key[0].startswith(FRENCH_CORPUS + "/")
            if q.bucket == "fr-fr" and not french:
                errors.append(f"{where} a French question on French text names English text")
            if q.bucket in ("en-en", "fr-en") and french:
                errors.append(f"{where} a question on English text names the French corpus")
            if q.bucket == "fr-en" and key[0] in rewritten:
                errors.append(f"{where} {key[0]} has a French rewrite: no cross-language answer there")
    total = sum(counts.values())
    if total < MIN_QUESTIONS:
        errors.append(f"{total} questions with an answer, fewer than {MIN_QUESTIONS}")
    for bucket, count in counts.items():
        if count < MIN_PER_BUCKET:
            errors.append(f"bucket {bucket}: {count} questions, fewer than {MIN_PER_BUCKET}")
    return errors


def _rewritten(sections: Sequence[Section], french_paths: Set[str]) -> Set[str]:
    """The English files the French corpus rewrites, named by each French file's first line.

    Each French file opens with `<!-- rewrite-of: docs/… -->`.
    """
    sources: Set[str] = set()
    for s in sections:
        if s.path in french_paths and s.occurrence == 0 and not s.heading:
            first = s.text.splitlines()[0] if s.text else ""
            if first.startswith("<!-- rewrite-of:"):
                sources.add(first[len("<!-- rewrite-of:"):].strip(" ->"))
    return sources
