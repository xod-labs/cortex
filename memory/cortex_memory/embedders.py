"""The embedders of ADR-016 §3.6: fastembed's, local, and an OpenAI-compatible endpoint's.

An ``Embedder`` counts and splits by its own tokens, so that every chunk, as embedded — its
heading path, and the model's prefix — holds in its window (§3.4). ``reserved`` is what the model
adds to every document: its special tokens — ``<s>`` and ``</s>``, measured on an empty text — and
its prefix, e5's ``passage: ``. ``count`` leaves the special tokens out.

The window is part of the model's id: two windows cut a section into different chunks, so their
points never share a collection.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from cortex_core.vectors import SparseVector

from .transport import header_secret, opener, reason


log = logging.getLogger(__name__)


class EmbedderError(Exception):
    """An embedder that cannot run: its message names what failed and what to do."""


@dataclass(frozen=True)
class ModelSpec:
    name: str
    trained: int                  # the window the model is used at: trained on, or measured at
    limit: int                    # where its position embeddings, fastembed or the bench stop
    query_prefix: str = ""
    passage_prefix: str = ""
    # A model outside fastembed's own list: its ONNX files, at one commit of their repository. A
    # new commit may give other vectors: it is a new entry, never an edit of this one.
    repo: str = ""
    revision: str = ""
    files: Tuple[str, ...] = ()   # the ONNX file, then its external data
    pooling: str = ""             # CLS or MEAN
    dimension: int = 0


#: The local models (§3.6): the default, bekko and voyage-4-nano, from the second bench, then the
#: four multilingual models fastembed 0.9.1 serves.
MODELS: Dict[str, ModelSpec] = {
    "ibm-granite/granite-embedding-97m-multilingual-r2": ModelSpec(
        "ibm-granite/granite-embedding-97m-multilingual-r2", 512, 512,
        repo="ibm-granite/granite-embedding-97m-multilingual-r2",
        revision="d0638e6c9b1f30388df3fd3187951b547c422883",
        files=("onnx/model.onnx",), pooling="CLS", dimension=384),
    "hotchpotch/bekko-embedding-v1-a8m": ModelSpec(
        "hotchpotch/bekko-embedding-v1-a8m", 512, 512,
        repo="hotchpotch/bekko-embedding-v1-a8m",
        revision="c721113d59a1d91b447450324f51c4b3332c924a",
        files=("onnx/model.onnx",), pooling="MEAN", dimension=384),
    "MongoDB/voyage-4-nano": ModelSpec(
        "MongoDB/voyage-4-nano", 512, 512,
        "Represent the query for retrieving supporting documents: ", "Represent the document for retrieval: ",
        repo="onnx-community/voyage-4-nano-ONNX",
        revision="fb6f32cceb63b6eac92e1fdc08e00d03c41cdf5a",
        files=("onnx/model.onnx", "onnx/model.onnx_data"), pooling="MEAN", dimension=2048),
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


#: What fastembed reads beside the ONNX file; the last one is not in every repository.
_TOKENIZER_FILES = ("config.json", "tokenizer.json", "tokenizer_config.json")
_OPTIONAL_FILES = ("special_tokens_map.json",)


def _pinned(spec: ModelSpec, cache_dir: Optional[str]) -> str:
    """The folder of a pinned model's files, downloaded once: no request when they are all there."""
    root = Path(cache_dir or Path.home() / ".cache" / "fastembed")
    folder = root / f"{spec.repo.replace('/', '--')}@{spec.revision[:12]}"
    needed = (*spec.files, *_TOKENIZER_FILES)
    if all((folder / name).is_file() for name in needed):
        return str(folder)
    from huggingface_hub import snapshot_download
    try:
        # Real files, not links into a cache: ONNX Runtime refuses external data behind a link.
        snapshot_download(spec.repo, revision=spec.revision, local_dir=str(folder),
                          allow_patterns=[*needed, *_OPTIONAL_FILES])
    except Exception as error:
        raise EmbedderError(f"{spec.name} could not be downloaded into {folder} ({type(error).__name__}: {error}). "
                            "With no network, copy that folder from a machine that has it, into the folder "
                            "CORTEX_MEMORY_MODELS names") from error
    missing = [name for name in needed if not (folder / name).is_file()]
    if missing:
        raise EmbedderError(f"{spec.name}: {spec.repo} lacks {', '.join(missing)} at {spec.revision[:12]}")
    return str(folder)


def _register(spec: ModelSpec) -> str:
    """Describe a pinned model to fastembed, once a process, and return the name it is given there: its
    own, since fastembed may know the repository already, with another file or another pooling."""
    from fastembed import TextEmbedding
    from fastembed.common.model_description import ModelSource, PoolingType
    name = f"{spec.repo}@{spec.revision}/{spec.files[0]}:{spec.pooling}"
    if not any(m["model"].lower() == name.lower() for m in TextEmbedding.list_supported_models()):
        TextEmbedding.add_custom_model(model=name, pooling=PoolingType[spec.pooling], normalization=True,
                                       sources=ModelSource(hf=spec.repo), dim=spec.dimension,
                                       model_file=spec.files[0], additional_files=list(spec.files[1:]))
    return name


def local_id(model: str, window: int = 0) -> str:
    """A local model's id, at a window or at its own, known before it loads."""
    window = window or (MODELS[model].trained if model in MODELS else 0)
    return f"fastembed:{model}" + (f"@{window}" if window else "")


def external_id(url: str, model: str, window: int, document_prefix: str = "") -> str:
    parsed = urllib.parse.urlsplit(url)
    named = f"openai-compatible:{parsed.netloc}{parsed.path.rstrip('/')}/{model}@{window}"
    return named + ("+" + hashlib.sha256(document_prefix.encode("utf-8")).hexdigest()[:8] if document_prefix else "")


class FastEmbedDense:
    """A dense fastembed model, on the CPU, its window a parameter (§3.4, §3.9)."""

    def __init__(self, model: str, *, window: Optional[int] = None, cache_dir: Optional[str] = None,
                 threads: Optional[int] = None):
        spec = MODELS.get(model)
        if spec is None:
            raise EmbedderError(f"{model} is not one of the local models: {', '.join(sorted(MODELS))}")
        window = window or spec.trained
        if not 0 < window <= spec.limit:
            raise EmbedderError(f"{model}: a window of {window} tokens is past its limit of {spec.limit}")
        try:
            from fastembed import TextEmbedding
        except ImportError as error:                                   # pragma: no cover
            raise EmbedderError("the local embedder needs fastembed: install xodlabs-cortex-memory") from error
        self.spec = spec
        self.window = window
        self.model_id = local_id(model, window)
        named, extra = model, {}
        if spec.repo:
            named = _register(spec)
            extra["specific_model_path"] = _pinned(spec, cache_dir)
        self._model = TextEmbedding(named, cache_dir=cache_dir, threads=threads, **extra)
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
#: What an unknown tokenizer is assumed to cut a text into: runs of letters, digits one by one,
#: signs one by one; ideographs and kana one by one too.
_UNIT = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff]|[^\W\d_\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff]+|\d|[^\w\s]|_")


class _Refused(Exception):
    """The endpoint refused the request's size, or its text: a smaller one may pass."""


class _TooSlow(Exception):
    """The endpoint did not answer in time."""


class OpenAICompatibleEmbedder:
    """Any endpoint speaking ``POST /v1/embeddings`` (§3.6), over the standard library's HTTP.

    It has no tokenizer: it estimates — a token per five letters of a word, per digit and per sign
    —, and keeps a quarter of its window spare. Its key is read from the environment variable its
    configuration names, never a file.

    The protocol does not say which text is a question and which a document: a model that tells
    them apart by a prefix is given its two prefixes. The documents' is part of the model's id,
    since it changes the vectors stored; the questions' is not.

    Requests start small and grow while the endpoint answers fast, so that a slow one is never
    sent more than it can answer in ``timeout``.
    """

    LETTERS_PER_TOKEN = 5
    FIRST_BATCH = 8
    ATTEMPTS = 4                          # of one request, when the endpoint is busy
    BUSY = (429, 502, 503, 504)

    def __init__(self, url: str, model: str, *, window: int = 512, key: str = "", key_env: Optional[str] = None,
                 timeout: float = 60.0, batch: int = 64, query_prefix: str = "", document_prefix: str = ""):
        if window <= 0:
            raise EmbedderError(f"the external embedder's window is a positive number of tokens, not {window}")
        if timeout <= 0:
            raise EmbedderError(f"the external embedder's timeout is a positive number of seconds, not {timeout}")
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise EmbedderError("the external embedder's URL is http(s)://host[:port][/path]")
        if "@" in parsed.netloc or parsed.query or parsed.fragment:     # it is shown, in errors and by status
            raise EmbedderError("the external embedder's URL holds no credentials and no query: its key goes in "
                                "the environment variable that key_env names")
        path = parsed.path.rstrip("/")
        if not path.endswith("/embeddings"):
            path = (path if path.endswith("/v1") else path + "/v1") + "/embeddings"
        self._endpoint = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
        self._model_name = model
        try:
            self._key = header_secret(os.environ.get(key_env, ""), f"${key_env}") if key_env else key
        except ValueError as error:
            raise EmbedderError(f"the external embedder's key: {error}") from None
        if key_env and not self._key:
            raise EmbedderError(f"the external embedder's key is read from ${key_env}, which is not set")
        self._opener = opener(self._endpoint)
        self._timeout = timeout
        self._batch = max(1, batch)
        self._size = min(self.FIRST_BATCH, self._batch)
        self._query_prefix = query_prefix
        self._document_prefix = document_prefix
        self.window = window
        self.reserved = window // 4 + self.count(document_prefix)
        if self.reserved >= window:
            raise EmbedderError(f"the documents' prefix leaves no room for text in a window of {window} tokens")
        self.model_id = external_id(url, model, window, document_prefix)
        self._dimension: Optional[int] = None

    @property
    def dimension(self) -> int:
        if self._dimension is None:
            self._dimension = len(self.embed_query("dimension"))
        return self._dimension

    def count(self, text: str) -> int:
        return sum(math.ceil(len(unit) / self.LETTERS_PER_TOKEN) for unit in _UNIT.findall(text))

    def split(self, text: str, *, budget: int, overlap: int) -> List[str]:
        # Words as units: a unit never spans a space, so a piece's count is the sum of its words'.
        if budget <= 0:
            raise ValueError("a piece's budget is a positive number of tokens")
        words: List[Tuple[int, int, int]] = []
        for match in _WORD.finditer(text):
            start, end = match.span()
            size = self.count(match.group())
            if size <= budget:
                words.append((start, end, size))
                continue
            for at in range(start, end, budget):       # one word longer than the budget: cut it,
                stop = min(at + budget, end)           # a character being a token at most
                words.append((at, stop, self.count(text[at:stop])))
        pieces, start = [], 0
        while start < len(words):
            end = start
            held = 0
            while end < len(words) and held + words[end][2] <= budget:
                held += words[end][2]
                end += 1
            pieces.append(text[words[start][0]:words[end - 1][1]])
            if end >= len(words):
                break
            back, shared = end, 0
            while back > start + 1 and shared + words[back - 1][2] <= overlap:
                shared += words[back - 1][2]
                back -= 1
            start = back
        return pieces

    def _request(self, texts: Sequence[str]) -> dict:
        body = json.dumps({"model": self._model_name, "input": list(texts)}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        for attempt in range(1, self.ATTEMPTS + 1):
            request = urllib.request.Request(self._endpoint, data=body, headers=headers, method="POST")
            try:
                with self._opener.open(request, timeout=self._timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as error:
                if error.code in self.BUSY and attempt < self.ATTEMPTS:
                    time.sleep(_wait(error.headers.get("Retry-After"), attempt))
                    continue
                said = f"{self._endpoint} answered {error.code}{_excerpt(error, self._key)}"
                if error.code in (400, 413, 422):
                    raise _Refused(said) from None
                check = "give the URL it redirects to" if 300 <= error.code < 400 else "check the model's name and the key"
                raise EmbedderError(f"{said}: {check}") from None
            except TimeoutError:
                raise _TooSlow() from None
            except (OSError, http.client.HTTPException, ValueError) as error:      # URLError is an OSError
                if isinstance(getattr(error, "reason", None), TimeoutError):      # on the way there: no answer is slow
                    raise EmbedderError(f"{self._endpoint} could not be reached in {self._timeout:g} s: check its URL") from None
                raise EmbedderError(f"{self._endpoint} could not be read ({reason(error)}): check its URL") from None
        raise AssertionError("unreachable")                                  # pragma: no cover

    def _post(self, texts: Sequence[str]) -> List[Tuple[float, ...]]:
        answer = self._request(texts)
        try:
            data = sorted(answer["data"], key=lambda item: item["index"])
            vectors = [tuple(float(x) for x in item["embedding"]) for item in data]
        except (KeyError, TypeError, ValueError):
            raise EmbedderError(f"{self._endpoint} did not answer as POST /v1/embeddings does") from None
        if len(vectors) != len(texts):
            raise EmbedderError(f"{self._endpoint} returned {len(vectors)} vectors for {len(texts)} texts")
        return vectors

    def _one(self, text: str) -> Tuple[float, ...]:
        """One text; a long one the endpoint refuses is sent again shorter, and the log says so."""
        sent = text
        while True:
            try:
                return self._post([sent])[0]
            except _TooSlow:
                raise EmbedderError(f"{self._endpoint} did not embed one text in {self._timeout:g} s: raise "
                                    "CORTEX_MEMORY_EMBEDDER_TIMEOUT") from None
            except _Refused as error:
                # Down to an eighth of the window, which any tokenizer holds: below, the text's
                # length is not what the endpoint refuses.
                if self.count(sent) <= max(8, self.window // 8):
                    raise EmbedderError(f"{error}: check the model's name and its window") from None
                sent = sent[:len(sent) * 3 // 4]
                log.warning("%s; its text is sent again, cut to %d of its %d characters",
                            error, len(sent), len(text))

    def embed_documents(self, texts: Sequence[str]) -> List[Tuple[float, ...]]:
        prefixed = [self._document_prefix + text for text in texts]
        out: List[Tuple[float, ...]] = []
        while len(out) < len(prefixed):
            batch = prefixed[len(out):len(out) + self._size]
            start = time.monotonic()
            try:
                out.extend(self._post(batch) if len(batch) > 1 else [self._one(batch[0])])
            except (_TooSlow, _Refused):               # from a batch alone: _one says its own
                self._size = max(1, len(batch) // 2)
                continue
            took = time.monotonic() - start
            if took > self._timeout / 3:
                self._size = max(1, self._size // 2)
            elif took < self._timeout / 8 and len(batch) == self._size:
                self._size = min(self._batch, self._size * 2)
        return out

    def embed_query(self, text: str) -> Tuple[float, ...]:
        return self._one(self._query_prefix + text)


def _wait(retry_after: Optional[str], attempt: int) -> float:
    """Seconds before the next attempt: what the endpoint asks, up to a minute, or 1, 2, 4."""
    try:
        return min(60.0, max(0.0, float(retry_after or "")))
    except ValueError:
        return float(2 ** (attempt - 1))


def _excerpt(error: urllib.error.HTTPError, key: str) -> str:
    """The start of what the endpoint says of its refusal, on one line, without the key it may quote."""
    try:
        text = " ".join(error.read(2000).decode("utf-8", "replace").split())
    except (OSError, http.client.HTTPException):                         # half an answer
        return ""
    text = text.replace(key, "…") if key else text
    return f" ({text[:200]})" if text else ""
