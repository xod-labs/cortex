"""Phase 3's measurement: every setup on the gold set, the decisions of §3.6 and §3.9, the cut of §3.7.

    python -m cortex_memory.bench models [--models DIR] [--json FILE] [--only NAME …]

Needs `xodlabs-cortex-memory`'s dependencies — fastembed and qdrant-client — and downloads the
models into DIR (`CORTEX_MEMORY_MODELS`) the first time. It runs by hand, or by the `memory-bench`
workflow; CI's suite never does.
"""

from __future__ import annotations

import json
import statistics
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .corpus import Key, Section
from .gold import BUCKETS, NO_ANSWER, Question
from .metrics import paired_bootstrap, size_for
from .models import Chunked, Engine, Setup, chunk_corpus
from .run import Scores, by_bucket, measure, summary

MINILM = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MPNET = "sentence-transformers/paraphrase-multilingual-mpnet-base-v2"
E5 = "intfloat/multilingual-e5-large"
POTION = "minishlab/potion-multilingual-128M"

#: Each model at the window it was trained on and, for the two paraphrase models, at 512 (§3.4).
DENSE = ((MINILM, 128), (MINILM, 512), (MPNET, 128), (MPNET, 512), (E5, 512), (POTION, 512))
#: BM25 with each stemmer the corpus could use, and miniCOIL, a control (§3.6).
SPARSE = ("Qdrant/bm25@english", "Qdrant/bm25@french", "Qdrant/bm25@unstemmed", "Qdrant/minicoil-v1")
#: Model sizes on disk, in GB, as fastembed 0.9.1 lists them: the last tie-break (§3.6).
SIZE_GB = {MINILM: 0.22, MPNET: 1.0, E5: 2.24, POTION: 0.51}

NONINFERIORITY = -0.15


def setups() -> List[Setup]:
    out = []
    for model, window in DENSE:
        out.append(Setup(model, window))
        out.extend(Setup(model, window, sparse) for sparse in SPARSE)
    return out


def _sparse_encoder(name: str, cache: Optional[str]):
    from ..embedders import FastEmbedSparse
    if name.startswith("Qdrant/bm25@"):
        language = name.split("@", 1)[1]
        return FastEmbedSparse("Qdrant/bm25", language=None if language == "unstemmed" else language, cache_dir=cache)
    return FastEmbedSparse(name, cache_dir=cache)


def extra_corpus(limit: int = 600) -> List[Section]:
    """A second corpus, unrelated to Cortex: the descriptions of the bench's own dependencies, as
    their packages carry them — enough to move every IDF, never an answer."""
    import importlib.metadata as md
    from ..sections import split_sections
    found: List[Section] = []
    for dist in sorted(md.distributions(), key=lambda d: (d.metadata["Name"] or "").lower()):
        text = dist.metadata.get_payload() if hasattr(dist.metadata, "get_payload") else None
        body = text if isinstance(text, str) else (dist.metadata.get("Description") or "")
        if len(body) < 400:
            continue
        found.extend(split_sections(f"extra/{dist.metadata['Name']}.md", body, "docs"))
        if len(found) >= limit:
            break
    return found[:limit]


# -- running -------------------------------------------------------------------------------------

def run(sections: Sequence[Section], questions: Sequence[Question], *, cache: Optional[str],
        only: Iterable[str] = (), log=print) -> Dict[str, dict]:
    from ..embedders import FastEmbedDense
    wanted = set(only)
    results: Dict[str, dict] = {}
    for model, window in DENSE:
        group = [s for s in setups() if (s.model, s.window) == (model, window)
                 and (not wanted or s.name in wanted)]
        if not group:
            continue
        log(f"{model}@{window}: loading")
        embedder = FastEmbedDense(model, window=window, cache_dir=cache)
        chunked = chunk_corpus(embedder, sections)
        start = time.perf_counter()
        chunked.dense = embedder.embed_documents(chunked.texts)
        chunked.embed_s = time.perf_counter() - start
        log(f"  {len(chunked.texts)} chunks embedded in {chunked.embed_s:.0f} s")
        sparse_cache: Dict[str, Tuple[object, list, float]] = {}
        for setup in group:
            sparse = sparse_vectors = None
            sparse_s = 0.0
            if setup.sparse:
                if setup.sparse not in sparse_cache:
                    encoder = _sparse_encoder(setup.sparse, cache)
                    t = time.perf_counter()
                    vectors = encoder.encode_documents(chunked.texts)
                    sparse_cache[setup.sparse] = (encoder, vectors, time.perf_counter() - t)
                sparse, sparse_vectors, sparse_s = sparse_cache[setup.sparse]
            engine = Engine(setup, embedder, sparse, chunked, sparse_vectors)
            scores = measure(setup.name, engine, questions, chunked.embed_s + sparse_s)
            results[setup.name] = _record(setup, engine, scores, chunked, questions)
            log(f"  {setup.name}: recall@10 {statistics.mean(scores.recall10.values()):.3f}, "
                f"median query {engine.median_ms():.0f} ms")
            engine.close()
    return results


def _record(setup: Setup, engine: Engine, scores: Scores, chunked: Chunked,
            questions: Sequence[Question]) -> dict:
    chunks = {w: [[list(k[0:1]) + [list(k[1]), k[2]], d, r, s] for k, d, r, s in engine.ask(w).chunks]
              for q in questions for w in q.wordings}
    return {"model": setup.model, "window": setup.window, "sparse": setup.sparse,
            "points": engine.points, "chunks_per_section": len(chunked.texts) / max(1, len(set(chunked.keys))),
            "index_s": scores.index_s, "median_query_ms": engine.median_ms(),
            "recall5": scores.recall5, "recall10": scores.recall10, "mrr": scores.mrr,
            "wording_gap": scores.wording_gap, "empty_on_none": scores.empty_on_none, "chunks": chunks}


# -- deciding ------------------------------------------------------------------------------------

def _scores(raw: dict) -> Scores:
    s = Scores(raw.get("name", ""))
    s.recall5, s.recall10, s.mrr = raw["recall5"], raw["recall10"], raw["mrr"]
    s.wording_gap, s.empty_on_none = raw["wording_gap"], raw["empty_on_none"]
    return s


def compare(a: Dict[str, float], b: Dict[str, float], ids: Sequence[str]) -> Tuple[float, float, float]:
    """``b − a`` on recall@10 over ``ids``: the mean, and its paired bootstrap interval."""
    return paired_bootstrap([a[i] for i in ids], [b[i] for i in ids])


def gate(setup: Dict[str, float], bm25: Dict[str, float], groups) -> dict:
    """§3.9: superior on French questions on English text, not inferior on the pooled same-language
    buckets."""
    pooled = [*groups["fr-fr"], *groups["en-en"]]
    sup = compare(bm25, setup, groups["fr-en"])
    noninf = compare(bm25, setup, pooled)
    return {"fr-en": sup, "same-language": noninf,
            "passes": sup[1] > 0 and noninf[1] > NONINFERIORITY}


def hybrid_verdict(hybrid: Dict[str, float], dense: Dict[str, float], groups) -> dict:
    """§3.6: superior on the identifiers, not inferior on the three other buckets pooled."""
    others = [i for b in BUCKETS if b != "identifiers" for i in groups[b]]
    sup = compare(dense, hybrid, groups["identifiers"])
    noninf = compare(dense, hybrid, others)
    return {"identifiers": sup, "others": noninf, "passes": sup[1] > 0 and noninf[1] > NONINFERIORITY}


def agreement(a: Dict[str, float], b: Dict[str, float], ids: Sequence[str]) -> float:
    """The share of questions on which two setups score alike — the simulation's coupling."""
    return sum(1 for i in ids if abs(a[i] - b[i]) < 1e-9) / len(ids)


# -- the cut -------------------------------------------------------------------------------------

T_GRID = tuple(round(0.30 + 0.05 * i, 2) for i in range(14))       # 0.30 … 0.95
R_GRID = (0, 3, 5, 10)


def _kept(chunks, t: float, r: int, s: float, relative: Optional[float] = None) -> List[Key]:
    best = max((c[3] for c in chunks if c[3] is not None), default=None)
    kept: List[Key] = []
    for key, dense, rank, score in chunks:
        keep = dense >= t
        if not keep and rank is not None and rank <= r and score is not None and score >= s:
            keep = relative is None or (best and score / best >= relative)
        if keep:
            k = (key[0], tuple(key[1]), key[2])
            if k not in kept:
                kept.append(k)
    return kept


def cut_curve(raw: dict, questions: Sequence[Question], *, rs: Sequence[int] = R_GRID,
              ss: Sequence[float] = (0.0,), relative: Optional[float] = None,
              ts: Sequence[float] = T_GRID) -> List[dict]:
    """Precision, recall and the share of no-answer questions left empty, for each (t, r, s).

    A model's cosines may sit in a narrow band — e5's between 0.75 and 0.90 —: ``ts`` gives a
    finer grid there."""
    out = []
    for t in ts:
        for r in rs:
            for s in ss:
                precision, recall, empty = [], [], []
                for q in questions:
                    for w in q.wordings:
                        kept = _kept(raw["chunks"][w], t, r, s, relative)
                        if q.bucket == NO_ANSWER:
                            empty.append(1.0 if not kept else 0.0)
                            continue
                        gold = set(q.gold)
                        hit = len(gold & set(kept))
                        recall.append(hit / len(gold))
                        precision.append(hit / len(kept) if kept else 1.0)
                out.append({"t": t, "r": r, "s": s, "precision": statistics.mean(precision),
                            "recall": statistics.mean(recall), "empty_on_none": statistics.mean(empty)})
    return out


def sparse_quantiles(raw: dict, questions: Sequence[Question]) -> List[float]:
    """The sparse scores of the hits each answered question's first sparse hit reached: s's scale."""
    scores = sorted(c[3] for q in questions for w in q.wordings for c in raw["chunks"][w] if c[3] is not None)
    if not scores:
        return []
    return [scores[int(p * (len(scores) - 1))] for p in (0.1, 0.25, 0.5, 0.75, 0.9)]


# -- the report ----------------------------------------------------------------------------------

def report(results: Dict[str, dict], baselines: Dict[str, Scores], questions: Sequence[Question]) -> dict:
    groups = by_bucket(questions)
    bm25 = baselines["bm25"].recall10
    out: Dict[str, object] = {"setups": {}, "gates": {}, "hybrid": {}}
    for name, raw in results.items():
        s = summary(_scores(raw), groups)
        out["setups"][name] = {"summary": s, "points": raw["points"], "median_query_ms": raw["median_query_ms"],
                               "index_s": raw["index_s"], "chunks_per_section": raw["chunks_per_section"]}
        out["gates"][name] = gate(raw["recall10"], bm25, groups)
        if raw["sparse"]:
            dense_name = name.split("+")[0]
            if dense_name in results:
                out["hybrid"][name] = hybrid_verdict(raw["recall10"], results[dense_name]["recall10"], groups)
    return out


def choose(results: Dict[str, dict], questions: Sequence[Question]) -> dict:
    """The default dense setup (§3.6): the best recall@10 over every question; of two whose
    difference is not significant, fewer points on the corpus, then the smaller model."""
    groups = by_bucket(questions)
    ids = groups["all"]
    dense = {n: r for n, r in results.items() if not r["sparse"]}
    mean = {n: statistics.mean(r["recall10"][i] for i in ids) for n, r in dense.items()}
    best = max(mean, key=mean.get)
    tied = []
    for n in dense:
        if n == best:
            tied.append(n)
            continue
        _, low, high = compare(dense[n]["recall10"], dense[best]["recall10"], ids)
        if low <= 0 <= high:
            tied.append(n)
    chosen = min(tied, key=lambda n: (dense[n]["points"], SIZE_GB[dense[n]["model"]]))
    return {"best": best, "tied": sorted(tied), "chosen": chosen, "mean": mean}


def resize(results: Dict[str, dict], chosen: str, questions: Sequence[Question]) -> List[dict]:
    """§3.9's sizing again, with the chosen dense setup's numbers and the agreement measured."""
    groups = by_bucket(questions)
    raw = results[chosen]
    rows = []
    hybrids = [n for n in results if n.startswith(chosen + "+")]
    coupling_ids = groups["identifiers"]
    for h in hybrids:
        p = statistics.mean(raw["recall10"][i] for i in coupling_ids)
        c = agreement(raw["recall10"], results[h]["recall10"], coupling_ids)
        n, achieved = size_for(p, 0.20, margin=0.0, target=0.8, coupling=c, ceiling=200)
        rows.append({"test": f"{h} over {chosen}, identifiers", "p": p, "coupling": c, "n": n, "power": achieved,
                     "have": len(coupling_ids)})
    return rows


def write_json(path: Path, results: Dict[str, dict]) -> None:
    path.write_text(json.dumps(results, sort_keys=True), encoding="utf-8")


def drift(setup: Setup, sections: Sequence[Section], questions: Sequence[Question], *,
          cache: Optional[str]) -> Dict[str, dict]:
    """One setup on the gold corpus alone, then with a second, unrelated corpus beside it in its
    collection: how far the IDF moves ``sparse_score``, and with it a cut's *s* (§3.7)."""
    from ..embedders import FastEmbedDense
    embedder = FastEmbedDense(setup.model, window=setup.window, cache_dir=cache)
    sparse = _sparse_encoder(setup.sparse, cache) if setup.sparse else None
    chunked = chunk_corpus(embedder, sections)
    chunked.dense = embedder.embed_documents(chunked.texts)
    vectors = sparse.encode_documents(chunked.texts) if sparse else None
    extra = chunk_corpus(embedder, extra_corpus())
    extra.dense = embedder.embed_documents(extra.texts)
    extra_vectors = sparse.encode_documents(extra.texts) if sparse else None
    out = {}
    for label, engine in (("alone", Engine(setup, embedder, sparse, chunked, vectors)),
                          ("with a second corpus", Engine(setup, embedder, sparse, chunked, vectors,
                                                          extra, extra_vectors))):
        scores = measure(setup.name, engine, questions)
        out[label] = _record(setup, engine, scores, chunked, questions)
        out[label]["extra_points"] = len(extra.texts) if label != "alone" else 0
        engine.close()
    return out
