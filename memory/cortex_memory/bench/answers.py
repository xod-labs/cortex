"""The answers level (`--answers`, ADR-016 §3.9): run by hand, never in CI.

A model answers each question three ways — with no context, with the gold sections, with what a
retriever returned — and a pinned judge scores each answer against the reference answer, by the
rubric of `memory/bench/rubric.md`, three runs a question, the median kept. These are MeMo's two
bounds: the retriever's score lands between no context and perfect retrieval.

Both models are reached through an OpenAI-compatible `POST /v1/chat/completions`, with the
standard library's HTTP client. The settings come from the environment, the key from the
variable it names — never a flag:

    CORTEX_MEMORY_BENCH_URL       the endpoint's base URL, e.g. https://api.example.com
    CORTEX_MEMORY_BENCH_KEY_ENV   the name of the variable holding its key
    CORTEX_MEMORY_BENCH_ANSWERER  the answering model's id
    CORTEX_MEMORY_BENCH_JUDGE     the judge's model id, pinned: written with the results
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from dataclasses import dataclass
from statistics import median
from typing import Callable, Dict, List, Mapping, Sequence

from .corpus import Key, Section
from .gold import NO_ANSWER, Question
from .retrievers import Retriever

RUNS = 3
CONDITIONS = ("none", "gold", "retrieved")
Chat = Callable[[str, str, str], str]          # model, system, user -> text


@dataclass(frozen=True)
class Settings:
    url: str
    key: str
    answerer: str
    judge: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        missing = [v for v in ("CORTEX_MEMORY_BENCH_URL", "CORTEX_MEMORY_BENCH_KEY_ENV",
                               "CORTEX_MEMORY_BENCH_ANSWERER", "CORTEX_MEMORY_BENCH_JUDGE") if not env.get(v)]
        if missing:
            raise SystemExit("the answers level needs " + ", ".join(missing))
        key_env = env["CORTEX_MEMORY_BENCH_KEY_ENV"]
        if not env.get(key_env):
            raise SystemExit(f"{key_env}, named by CORTEX_MEMORY_BENCH_KEY_ENV, holds no key")
        return cls(env["CORTEX_MEMORY_BENCH_URL"].rstrip("/"), env[key_env],
                   env["CORTEX_MEMORY_BENCH_ANSWERER"], env["CORTEX_MEMORY_BENCH_JUDGE"])


def http_chat(settings: Settings) -> Chat:
    def chat(model: str, system: str, user: str) -> str:
        body = json.dumps({"model": model, "temperature": 0,
                           "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": user}]}).encode()
        request = urllib.request.Request(settings.url + "/v1/chat/completions", data=body, headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {settings.key}"})
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.load(response)["choices"][0]["message"]["content"]
    return chat


ANSWER_SYSTEM = ("You answer questions about Cortex, a framework of AI agents. Answer in a few "
                 "lines, in the question's language. When context is given, rely on it; when it "
                 "does not hold the answer, say so.")


def context_of(keys: Sequence[Key], text_of: Mapping[Key, str]) -> str:
    return "\n\n".join(f"[{k[0]} — {' > '.join(k[1])}]\n{text_of[k]}" for k in keys if k in text_of)


def judge_score(chat: Chat, judge: str, rubric: str, q: Question, answer: str) -> int:
    """The median of three runs of the judge, each an integer from the rubric's scale."""
    user = (f"Question:\n{q.question}\n\nReference answer:\n{q.answer}\n\nAnswer to score:\n{answer}\n\n"
            "Reply with the score alone.")
    scores = []
    for _ in range(RUNS):
        reply = chat(judge, rubric, user)
        found = re.search(r"\d+", reply)
        scores.append(int(found.group()) if found else 0)
    return int(median(scores))


def run_answers(questions: Sequence[Question], sections: Sequence[Section], retriever: Retriever,
                rubric: str, settings: Settings, chat: Chat, k: int = 5) -> Dict[str, Dict[str, int]]:
    """Per question, the judged score of each condition."""
    text_of = {s.key: s.text for s in sections}
    results: Dict[str, Dict[str, int]] = {}
    for q in questions:
        if q.bucket == NO_ANSWER:
            continue
        retrieved: List[Key] = []
        for hit in retriever(q.question, k):
            retrieved.extend(sorted(hit))
        contexts = {"none": "", "gold": context_of(q.gold, text_of), "retrieved": context_of(retrieved, text_of)}
        results[q.id] = {}
        for condition in CONDITIONS:
            user = q.question if not contexts[condition] else f"Context:\n{contexts[condition]}\n\nQuestion:\n{q.question}"
            answer = chat(settings.answerer, ANSWER_SYSTEM, user)
            results[q.id][condition] = judge_score(chat, settings.judge, rubric, q, answer)
    return results
