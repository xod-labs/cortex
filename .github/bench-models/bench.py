"""One model through the engine's own chunker, store and gold set: dense, then with BM25 French and English.

    bench.py MODEL        reads /repo and $HF_HOME, writes /out/<model>.json

Every model embeds with sentence-transformers, in full precision, with the prompts its authors give:
those of its repository, or of its card when the repository holds none (`prompts` in models.json).
The vectors are saved in slices, so a run that is cut short resumes where it stopped.
"""
import hashlib
import json
import os
import statistics
import sys
import time
from pathlib import Path

REPO = Path("/repo")
sys.path[:0] = [str(REPO / "core"), str(REPO / "memory")]

import numpy as np
import torch
from sentence_transformers import SentenceTransformer

from cortex_memory.bench import sweep
from cortex_memory.bench.__main__ import _load, baselines
from cortex_memory.bench.models import Engine, Setup, chunk_corpus
from cortex_memory.bench.run import by_bucket, measure
from cortex_memory.embedders import _pieces

HERE = Path(__file__).resolve().parent
OUT = Path("/out")
WINDOW = 512          # the engine's window, the same for every model
SLICE = 96            # chunks embedded, then saved, at a time
SPARSE = ("Qdrant/bm25@french", "Qdrant/bm25@english")


class Embedder:
    """A sentence-transformers model behind the engine's embedder interface."""

    def __init__(self, entry):
        name = entry["model"]
        self.model = SentenceTransformer(
            name, revision=entry["revision"], device="cpu",
            trust_remote_code=entry.get("custom_code", False), model_kwargs={"torch_dtype": torch.float32},
            config_kwargs=entry.get("config"),      # one model asks for a GPU's attention unless told otherwise
        )
        self.model.max_seq_length = self.window = WINDOW
        self.model_id = f"st:{name}@{WINDOW}"
        known = dict(self.model.prompts or {})
        self.query, self.document = entry.get("prompts") or (
            known.get("query") or known.get("web_search_query") or known.get("Retrieval-query") or "",
            known.get("document") or known.get("passage") or known.get("Retrieval-document") or "",
        )
        tokenizer = self.model.tokenizer
        self.tokenizer = getattr(tokenizer, "tokenizer", tokenizer)      # a multimodal processor holds its own
        self.reserved = len(self.tokenizer("")["input_ids"]) + 1 + self.count(self.document)
        self.dimension = len(self.embed_query("dimension"))

    def _tokens(self, text, **options):
        return self.tokenizer(text, add_special_tokens=False, truncation=False, verbose=False, **options)

    def count(self, text):
        return len(self._tokens(text)["input_ids"]) if text else 0

    def split(self, text, *, budget, overlap):
        offsets = [tuple(pair) for pair in self._tokens(text, return_offsets_mapping=True)["offset_mapping"]]
        return _pieces(offsets, text, budget, overlap)

    def _embed(self, texts, prompt, batch):
        vectors = self.model.encode(
            texts, prompt=prompt or None, batch_size=batch, normalize_embeddings=True, show_progress_bar=False,
        )
        return [tuple(map(float, vector)) for vector in vectors]

    def embed_documents(self, texts):
        return self._embed(list(texts), self.document, 16)

    def embed_query(self, text):
        return self._embed([text], self.query, 1)[0]


def saved(path, signature):
    """A slice saved by an earlier run, or None: another content, or a file cut short."""
    try:
        with np.load(path) as data:
            return (data["vectors"], float(data["seconds"])) if str(data["signature"]) == signature else None
    except Exception:
        return None


def embed_corpus(embedder, texts, folder):
    """Every text's vector and the seconds spent: longest first, each slice saved atomically."""
    folder.mkdir(parents=True, exist_ok=True)
    order = sorted(range(len(texts)), key=lambda i: (-len(texts[i]), i))
    vectors, spent, reused = [None] * len(texts), 0.0, 0
    for start in range(0, len(order), SLICE):
        ids = order[start:start + SLICE]
        content = [embedder.model_id, embedder.document, *(texts[i] for i in ids)]
        signature = hashlib.sha256("\0".join(content).encode()).hexdigest()
        path = folder / f"{start:05d}.npz"
        found = saved(path, signature)
        reused += found is not None
        if found is None:
            began = time.perf_counter()
            found = np.asarray(embedder.embed_documents([texts[i] for i in ids])), time.perf_counter() - began
            with open(path.with_suffix(".tmp"), "wb") as handle:
                np.savez(handle, vectors=found[0], seconds=found[1], signature=signature)
            os.replace(path.with_suffix(".tmp"), path)
        spent += found[1]
        print(f"{min(start + SLICE, len(order))}/{len(order)} chunks, {spent:.0f} s", flush=True)
        for i, vector in zip(ids, found[0]):
            vectors[i] = tuple(map(float, vector))
    print(f"slices reused: {reused}", flush=True)
    return vectors, spent


def main():
    entry = next(m for m in json.loads((HERE / "models.json").read_text(encoding="utf-8")) if m["model"] == sys.argv[1])
    name, slug = entry["model"], entry["model"].replace("/", "__")
    torch.set_num_threads(len(os.sched_getaffinity(0)))
    sections, questions = _load(REPO)
    buckets = by_bucket(questions)
    bm25 = baselines(REPO)["bm25"].recall10
    encoders = {sparse: sweep._sparse_encoder(sparse, f"{os.environ['HF_HOME']}/fastembed") for sparse in SPARSE}

    embedder = Embedder(entry)
    corpus = chunk_corpus(embedder, sections)
    print(f"{name}: {embedder.dimension} dimensions, {len(corpus.texts)} chunks, "
          f"query {embedder.query!r}, document {embedder.document!r}", flush=True)
    corpus.dense, corpus.embed_s = embed_corpus(embedder, corpus.texts, OUT / "slices")

    results = {}
    for sparse in (None, *SPARSE):
        encoder = encoders.get(sparse)
        setup = Setup(name, WINDOW, sparse)
        engine = Engine(setup, embedder, encoder, corpus, encoder.encode_documents(corpus.texts) if encoder else None)
        record = sweep._record(setup, engine, measure(setup.name, engine, questions, corpus.embed_s), corpus, questions)
        engine.close()
        recall = record["recall10"]
        record["gate"] = sweep.gate(recall, bm25, buckets)
        record["means"] = {b: statistics.mean(recall[i] for i in ids) for b, ids in buckets.items() if b != "none"}
        record["dim"] = embedder.dimension
        if sparse:
            record["hybrid"] = sweep.hybrid_verdict(recall, results["dense"]["recall10"], buckets)
        results[sparse.split("@")[1] if sparse else "dense"] = record
        means = ", ".join(f"{b} {mean:.3f}" for b, mean in record["means"].items())
        print(f"{sparse or 'dense'}: {means}, gate {'passed' if record['gate']['passes'] else 'failed'}", flush=True)
    (OUT / f"{slug}.json").write_text(json.dumps(results), encoding="utf-8")


if __name__ == "__main__":
    main()
