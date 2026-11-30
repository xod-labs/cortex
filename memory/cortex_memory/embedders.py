"""The embedders of ADR-016 §3.6: fastembed's, local, and an OpenAI-compatible endpoint's.

An ``Embedder`` counts and splits by its own tokens, so that every chunk, as embedded — its
heading path, and the model's prefix — holds in its window (§3.4). ``reserved`` is what the model
adds to every document: its special tokens — ``<s>`` and ``</s>``, measured on an empty text — and
its prefix, e5's ``passage: ``. ``count`` leaves the special tokens out.

The window is part of the model's id: two windows cut a section into different chunks, so their
points never share a collection.
"""

from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from cortex_core.vectors import SparseVector


class EmbedderError(Exception):
    """An embedder that cannot run: its message names what failed and what to do."""


@dataclass(frozen=True)
class ModelSpec:
    name: str
    trained: int                  # the window the model was trained on
    limit: int                    # where its position embeddings, or fastembed, stop
    query_prefix: str = ""
    passage_prefix: str = ""


#: The multilingual models fastembed 0.9.1 serves (§3.6), with the window each was trained on.
MODELS: Dict[str, ModelSpec] = {
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2": ModelSpec(
        "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2", 128, 512),
    "sentence-transformers/paraphrase-multilingual-mpnet-base-v2": ModelSpec(
        "sentence-transformers/paraphrase-multilingual-mpnet-base-v2", 128, 512),
    "intfloat/multilingual-e5-large": ModelSpec(
        "intfloat/multilingual-e5-large", 512, 512, "query: ", "passage: "),
    "minishlab/potion-multilingual-128M": ModelSpec(
        "minishlab/potion-multilingual-128M", 512, 512),
}

#: The sparse encoders: BM25, whose stemmer is one language per encoder, and miniCOIL, a control.
SPARSE_MODELS = ("Qdrant/bm25", "Qdrant/minicoil-v1")


def _pieces(spans: Sequence[Tuple[int, int]], text: str, budget: int, overlap: int) -> List[str]:
    """Cut ``text`` into pieces of at most ``budget`` tokens, ``overlap`` shared between two."""
    if budget <= 0:
        raise ValueError("a piece's budget is a positive number of tokens")
    if not spans:
        return [text.strip()] if text.strip() else []
    if len(spans) <= budget:
        return [text.strip()]
    step = max(1, budget - overlap)
    pieces = []
    for start in range(0, len(spans), step):
        window = spans[start:start + budget]
        pieces.append(text[window[0][0]:window[-1][1]].strip())
        if start + budget >= len(spans):
            break
    return [p for p in pieces if p]


class FastEmbedDense:
    """A dense fastembed model, on the CPU, its window a parameter (§3.4, §3.9)."""

    def __init__(self, model: str, *, window: Optional[int] = None, cache_dir: Optional[str] = None,
                 threads: Optional[int] = None):
        spec = MODELS.get(model)
        if spec is None:
            raise EmbedderError(f"{model} is not one of the multilingual models: {', '.join(sorted(MODELS))}")
        window = window or spec.trained
        if not 0 < window <= spec.limit:
            raise EmbedderError(f"{model}: a window of {window} tokens is past its limit of {spec.limit}")
        try:
            from fastembed import TextEmbedding
        except ImportError as error:                                   # pragma: no cover
            raise EmbedderError("the local embedder needs fastembed: install xodlabs-cortex-memory") from error
        self.spec = spec
        self.window = window
        self.model_id = f"fastembed:{model}@{window}"
        self._model = TextEmbedding(model, cache_dir=cache_dir, threads=threads)
        inner = self._model.model
        if hasattr(inner, "_ensure_tokenizer"):
            inner._ensure_tokenizer()
        self._tokenizer = inner.tokenizer
        # fastembed truncates at the length its configuration gives — 128 for the two paraphrase
        # models, 512 for the others —; the window the bench chooses replaces it.
        self._tokenizer.enable_truncation(max_length=window)
        # Counting and splitting read the whole text: a copy that never truncates.
        from tokenizers import Tokenizer
        self._counter = Tokenizer.from_str(self._tokenizer.to_str())
        self._counter.no_truncation()
        self._counter.no_padding()
        self._special = len(self._counter.encode("").ids)
        self.reserved = self._special + self.count(spec.passage_prefix)
        self.dimension = len(self.embed_query("dimension"))

    def _spans(self, text: str) -> List[Tuple[int, int]]:
        return list(self._counter.encode(text, add_special_tokens=False).offsets)

    def count(self, text: str) -> int:
        return len(self._counter.encode(text, add_special_tokens=False).ids) if text else 0

    def split(self, text: str, *, budget: int, overlap: int) -> List[str]:
        return _pieces(self._spans(text), text, budget, overlap)

    def embed_documents(self, texts: Sequence[str]) -> List[Tuple[float, ...]]:
        prefix = self.spec.passage_prefix
        return [tuple(float(x) for x in v) for v in self._model.embed([prefix + t for t in texts], batch_size=32)]

    def embed_query(self, text: str) -> Tuple[float, ...]:
        return tuple(float(x) for x in next(iter(self._model.embed([self.spec.query_prefix + text]))))


class FastEmbedSparse:
    """A sparse fastembed encoder. BM25's stemmer and stop words are one language per encoder."""

    def __init__(self, model: str = "Qdrant/bm25", *, language: Optional[str] = "english",
                 cache_dir: Optional[str] = None):
        if model not in SPARSE_MODELS:
            raise EmbedderError(f"{model} is not one of the sparse encoders: {', '.join(SPARSE_MODELS)}")
        try:
            from fastembed import SparseTextEmbedding
        except ImportError as error:                                   # pragma: no cover
            raise EmbedderError("the sparse encoder needs fastembed: install xodlabs-cortex-memory") from error
        kwargs = {}
        if model == "Qdrant/bm25":
            kwargs = {"disable_stemmer": True} if language is None else {"language": language}
        self.model_id = f"fastembed:{model}" + (f"@{language or 'unstemmed'}" if model == "Qdrant/bm25" else "")
        self._model = SparseTextEmbedding(model, cache_dir=cache_dir, **kwargs)

    @staticmethod
    def _vector(e) -> SparseVector:
        pairs = sorted(zip((int(i) for i in e.indices), (float(v) for v in e.values)))
        return SparseVector(tuple(i for i, _ in pairs), tuple(v for _, v in pairs))

    def encode_documents(self, texts: Sequence[str]) -> List[SparseVector]:
        return [self._vector(e) for e in self._model.embed(list(texts), batch_size=64)]

    def encode_query(self, text: str) -> SparseVector:
        return self._vector(next(iter(self._model.query_embed(text))))


_WORD = re.compile(r"\S+")


class OpenAICompatibleEmbedder:
    """Any endpoint speaking ``POST /v1/embeddings`` (§3.6), over the standard library's HTTP.

    It has no tokenizer: it counts four characters a token, and keeps a quarter of its window
    spare. Its key is read from the environment variable its configuration names, never a file.
    """

    CHARS_PER_TOKEN = 4

    def __init__(self, url: str, model: str, *, window: int = 512, key_env: Optional[str] = None,
                 timeout: float = 60.0, batch: int = 64):
        if window <= 0:
            raise EmbedderError(f"the external embedder's window is a positive number of tokens, not {window}")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise EmbedderError(f"the external embedder's URL is http(s)://host[:port][/path], not {url!r}")
        path = parsed.path.rstrip("/")
        if not path.endswith("/embeddings"):
            path = (path if path.endswith("/v1") else path + "/v1") + "/embeddings"
        self._endpoint = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
        self._model_name = model
        self._key_env = key_env
        if key_env and not os.environ.get(key_env):
            raise EmbedderError(f"the external embedder's key is read from ${key_env}, which is not set")
        self._timeout = timeout
        self._batch = batch
        self.window = window
        self.reserved = window // 4
        self.model_id = f"openai-compatible:{parsed.netloc}{parsed.path.rstrip('/')}/{model}@{window}"
        self._dimension: Optional[int] = None

    @property
    def dimension(self) -> int:
        if self._dimension is None:
            self._dimension = len(self.embed_query("dimension"))
        return self._dimension

    def count(self, text: str) -> int:
        return math.ceil(len(text) / self.CHARS_PER_TOKEN)

    def split(self, text: str, *, budget: int, overlap: int) -> List[str]:
        # Words as units, each counted by its characters: a piece of `budget` tokens holds at
        # most `budget × 4` characters.
        if budget <= 0:
            raise ValueError("a piece's budget is a positive number of tokens")
        words = [m.span() for m in _WORD.finditer(text)]
        limit, keep = budget * self.CHARS_PER_TOKEN, overlap * self.CHARS_PER_TOKEN
        pieces, start = [], 0
        while start < len(words):
            end = start
            while end < len(words) and words[end][1] - words[start][0] <= limit:
                end += 1
            if end == start:                       # one word longer than the budget: cut it
                s, e = words[start]
                pieces.append(text[s:s + limit])
                words[start] = (s + limit, e)
                continue
            pieces.append(text[words[start][0]:words[end - 1][1]])
            if end >= len(words):
                break
            back = end
            while back > start + 1 and words[end - 1][1] - words[back - 1][0] < keep:
                back -= 1
            start = max(start + 1, back)
        return pieces

    def _post(self, texts: Sequence[str]) -> List[Tuple[float, ...]]:
        body = json.dumps({"model": self._model_name, "input": list(texts)}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._key_env:
            headers["Authorization"] = f"Bearer {os.environ.get(self._key_env, '')}"
        request = urllib.request.Request(self._endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                answer = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise EmbedderError(f"{self._endpoint} answered {error.code}: check the model's name and the key") from None
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise EmbedderError(f"{self._endpoint} could not be read ({error}): check its URL") from None
        try:
            data = sorted(answer["data"], key=lambda item: item["index"])
            vectors = [tuple(float(x) for x in item["embedding"]) for item in data]
        except (KeyError, TypeError, ValueError):
            raise EmbedderError(f"{self._endpoint} did not answer as POST /v1/embeddings does") from None
        if len(vectors) != len(texts):
            raise EmbedderError(f"{self._endpoint} returned {len(vectors)} vectors for {len(texts)} texts")
        return vectors

    def embed_documents(self, texts: Sequence[str]) -> List[Tuple[float, ...]]:
        out: List[Tuple[float, ...]] = []
        for start in range(0, len(texts), self._batch):
            out.extend(self._post(texts[start:start + self._batch]))
        return out

    def embed_query(self, text: str) -> Tuple[float, ...]:
        return self._post([text])[0]
