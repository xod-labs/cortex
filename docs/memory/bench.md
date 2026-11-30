# The memory bench

How every choice of the memory engine is made, and how the next records are checked —
[ADR-016](../adr/ADR-016-memory-engine.md) §3.9. This page holds its results: a line per
measurement, never rewritten. A release that changes the default model, the fusion or the overlap
adds a line, and says why.

## What it measures

- **The corpus** — the sections a project of this repository reads (§3.4): the markdown files of
  `agents/` and the two context files, class `cascade`; those of `docs/`, class `docs`; and a French
  corpus written for the bench, `memory/bench/corpus/fr/`, a French rewriting of three guides —
  [creating a theme](../creating-a-theme.md), [who pins the version](../who-pins-the-version.md) and
  [moving to xod-labs](../moving-to-xod-labs.md) — under the repository's licence, Apache 2.0. Each
  French file names the guide it rewrites on its first line. A section is keyed by its path, its
  heading path and its occurrence. This page and the rest of `docs/memory/` are left out: they
  change with every measurement, and would move the numbers they record.
- **The gold set** — `memory/bench/gold.jsonl`, written by hand and reviewed like code: four buckets
  that do not overlap, each question with a paraphrase, the sections that answer it, and a
  reference answer of a few lines. French questions on English text target only sections with no
  French rewrite. Questions whose answer the corpus does not hold sit outside the buckets.
- **Retrieval** — recall@5, recall@10 and MRR, per bucket and over every question with an answer.
  Hits are folded to their sections, so that a section counts once and a file the stem match
  returns counts as every section of it. A question's value is the mean over its two wordings, so
  that a paraphrase is resampled with its question; the *wording gap* is the mean of
  |recall@10 of the question − recall@10 of its paraphrase|.
- **Three baselines** — the stem match, what the runtime finds by name today
  (`runtime/cortex_runtime/context.py`: a file's stem as a whole word of the query); Okapi BM25 over
  sections, standard library only (k1 = 1.2, b = 0.75, no stemming); and perfect retrieval, the gold
  sections themselves.
- **Comparisons** — a paired bootstrap of the difference, 10,000 resamples, a 95% percentile
  interval, seeded: the same data give the same interval.

## Running it

From `memory/`, with Python 3.11 or later and nothing installed:

```bash
python3 -m cortex_memory.bench check          # every gold key is a section; the buckets' sizes
python3 -m cortex_memory.bench run            # the three baselines, per bucket
python3 -m cortex_memory.bench size           # each bucket's size, from BM25's numbers
python3 -m cortex_memory.bench answers        # the answers level — by hand, see below
```

CI runs the suite, `check` and `run` (`memory tests`), on every change to the component, the spec
or the docs: a question whose answer moves must follow it. `cortex-memory bench` takes these over
in phase 4.

The real setups need the component's dependencies — `fastembed` and `qdrant-client` — and download
the models, gigabytes, into `CORTEX_MEMORY_MODELS` the first time:

```bash
python3 -m cortex_memory.bench models --json results.json   # every setup, against BM25
CORTEX_MEMORY_TEST_MODELS=1 python3 -m unittest tests.test_embedders   # each model's window
```

The `memory-bench` workflow runs both by hand, on CI's runner, and keeps the numbers as an artifact.

## Results

### 2026-11-29 — phase 1, the baselines

Corpus: `agents/`, `docs/` and the context files at `c4bb224b`, and the French corpus of this
change — 1,850 sections. Gold set: 144 questions with an answer, and 8 with none. Run twice, the
same numbers.

| Retriever | Bucket | n | recall@5 | recall@10 | MRR | wording gap |
|---|---|---|---|---|---|---|
| stem | fr-fr | 31 | 0.000 | 0.000 | 0.000 | 0.000 |
| stem | en-en | 28 | 0.000 | 0.000 | 0.000 | 0.000 |
| stem | fr-en | 30 | 0.000 | 0.000 | 0.000 | 0.000 |
| stem | identifiers | 55 | 0.000 | 0.000 | 0.000 | 0.000 |
| stem | all | 144 | 0.000 | 0.000 | 0.000 | 0.000 |
| bm25 | fr-fr | 31 | 0.855 | 0.952 | 0.691 | 0.097 |
| bm25 | en-en | 28 | 0.696 | 0.821 | 0.559 | 0.357 |
| bm25 | fr-en | 30 | 0.000 | 0.017 | 0.003 | 0.033 |
| bm25 | identifiers | 55 | 0.586 | 0.659 | 0.508 | 0.536 |
| bm25 | all | 144 | 0.543 | 0.620 | 0.452 | 0.302 |
| perfect | all | 144 | 1.000 | 1.000 | 1.000 | 0.000 |

- **The stem match finds nothing.** No question names a file by its stem: what an agent finds by
  name today, it finds only when the user already says the file's name. It leaves each question
  with no answer empty, as perfect retrieval does — by finding nothing at all.
- **BM25 over sections is the bar to beat**: 0.620 recall@10 over every question. It does well
  where the question's words are the text's — French on French, English on English — and fails
  where they are not: 0.017 on French questions on English text, where a model must show its worth.
  It returns hits for every question with no answer: words alone cannot tell no answer from a weak
  one.
- **Paraphrases move BM25**: a wording gap of 0.36 on English questions and 0.54 on identifiers,
  where the paraphrase is often in the other language.
- BM25 − stem, recall@10 over every question: **+0.620**, interval [+0.557, +0.681].
- Timings, on the machine that measured them and never compared: BM25 indexes in 0.10 s and answers
  in under 1 ms; the stem match needs no index.

### Bucket sizes — the simulation of §3.9

Each test the gate carries is simulated on 0/1 outcomes: 300 benches of n questions, each a paired
bootstrap of 1,000 resamples, from BM25's measured recall@10. The two setups agree on a question as
far as their recalls allow half of the time, and draw apart the other half — real setups sit
between these two. The smallest n, from 25 by 5 (from 50 by 10 when pooled), whose test passes
80% of the time:

| Test | Bucket | BM25 recall@10 | Effect | n | Power | Gold set |
|---|---|---|---|---|---|---|
| superiority over BM25 | fr-en | 0.017 | +20 points | 30 | 0.82 | 30 |
| hybrid over dense | identifiers | 0.659 | +20 points | 55 | 0.82 | 55 |
| non-inferiority, margin −15 points | fr-fr + en-en, pooled | 0.890 | none | 50, 25 each | 0.88 | 31 + 28 |

The identifiers' test compares hybrid with dense alone, whose numbers phase 3 measures: BM25's
recall stands in for dense alone until then, and phase 3 runs the simulation again with dense's.

### The answers level — pending

> **Pending, for the maintainer:** the answers level has not been run. It needs a model endpoint
> and a key — `CORTEX_MEMORY_BENCH_URL`, `CORTEX_MEMORY_BENCH_KEY_ENV`,
> `CORTEX_MEMORY_BENCH_ANSWERER` and `CORTEX_MEMORY_BENCH_JUDGE`, an OpenAI-compatible
> `/v1/chat/completions` — and is run by hand, never in CI. Its results, with the answering model's
> id, the judge's id and the rubric's commit, land here as their own line.

The answers level asks a model each question three ways — with no context, with the gold sections,
with BM25's first five hits — and a judge scores each answer against the reference answer by
[the rubric](../../memory/bench/rubric.md), from 0 to 4, three runs a question, the median kept.
These are the two bounds of MeMo (arXiv 2605.15156): a retriever's score lands between no context
and perfect retrieval.

### 2026-11-30 — phase 3, the models

Corpus and gold set as phase 1's: 1,850 sections, 144 questions with an answer and 8 with none,
each asked in both its wordings. Every setup runs through the engine itself: the service's chunker
(§3.4), the qdrant backend in memory (§3.5), the fusion of §3.1. A setup's hits are its first ten
distinct sections, as BM25's are: a section's chunks are folded to it. Measured on a 16-core
x86-64 machine under WSL2, `fastembed` 0.9.1, `qdrant-client` 1.20.0, CPU only — never CI's
runner, whose timings the `memory-bench` workflow gives.

**Setups.** The four multilingual models of §3.6, each at the window it was trained on and, for the
two paraphrase models, at 512 too; each dense alone, and fused with each sparse encoder: BM25 with
the English stemmer, the French one, none, and miniCOIL as a control. fastembed's BM25 takes one
stemmer per encoder, never one per text: a corpus in two languages is stemmed in one of them.

| Setup | points | fr-fr | en-en | fr-en | identifiers | all r@10 | all r@5 | all MRR | none empty | index s | query ms |
|---|---|---|---|---|---|---|---|---|---|---|---|
| multilingual-e5-large@512 | 2100 | 0.968 | 0.804 | 0.600 | 0.832 | **0.807** | 0.707 | 0.576 | 0.00 | 2117 | 176 |
| multilingual-e5-large@512+bm25@english | 2100 | 1.000 | 0.857 | 0.550 | 0.873 | **0.830** | 0.734 | 0.599 | 0.00 | 2118 | 217 |
| multilingual-e5-large@512+bm25@french | 2100 | 0.984 | 0.911 | 0.633 | 0.905 | **0.866** | 0.807 | 0.661 | 0.00 | 2118 | 221 |
| multilingual-e5-large@512+bm25@unstemmed | 2100 | 1.000 | 0.911 | 0.517 | 0.877 | **0.835** | 0.755 | 0.586 | 0.00 | 2118 | 227 |
| multilingual-e5-large@512+minicoil-v1 | 2100 | 1.000 | 0.857 | 0.550 | 0.873 | **0.830** | 0.736 | 0.587 | 0.00 | 2293 | 310 |
| paraphrase-multilingual-MiniLM-L12-v2@128 | 5165 | 0.581 | 0.679 | 0.433 | 0.595 | **0.575** | 0.472 | 0.350 | 0.00 | 175 | 56 |
| paraphrase-multilingual-MiniLM-L12-v2@128+bm25@english | 5165 | 0.968 | 0.839 | 0.433 | 0.827 | **0.778** | 0.700 | 0.522 | 0.00 | 176 | 168 |
| paraphrase-multilingual-MiniLM-L12-v2@128+bm25@french | 5165 | 0.919 | 0.839 | 0.517 | 0.845 | **0.792** | 0.710 | 0.545 | 0.00 | 176 | 178 |
| paraphrase-multilingual-MiniLM-L12-v2@128+bm25@unstemmed | 5165 | 0.968 | 0.875 | 0.417 | 0.832 | **0.783** | 0.707 | 0.530 | 0.00 | 176 | 170 |
| paraphrase-multilingual-MiniLM-L12-v2@128+minicoil-v1 | 5165 | 0.919 | 0.821 | 0.417 | 0.814 | **0.755** | 0.672 | 0.520 | 0.00 | 278 | 261 |
| paraphrase-multilingual-MiniLM-L12-v2@512 | 2097 | 0.500 | 0.250 | 0.200 | 0.327 | **0.323** | 0.278 | 0.208 | 0.00 | 247 | 49 |
| paraphrase-multilingual-MiniLM-L12-v2@512+bm25@english | 2097 | 0.903 | 0.589 | 0.317 | 0.564 | **0.590** | 0.491 | 0.388 | 0.00 | 248 | 141 |
| paraphrase-multilingual-MiniLM-L12-v2@512+bm25@french | 2097 | 0.919 | 0.643 | 0.400 | 0.645 | **0.653** | 0.519 | 0.418 | 0.00 | 248 | 145 |
| paraphrase-multilingual-MiniLM-L12-v2@512+bm25@unstemmed | 2097 | 0.935 | 0.625 | 0.283 | 0.605 | **0.613** | 0.479 | 0.384 | 0.00 | 248 | 147 |
| paraphrase-multilingual-MiniLM-L12-v2@512+minicoil-v1 | 2097 | 0.919 | 0.464 | 0.267 | 0.595 | **0.571** | 0.479 | 0.384 | 0.00 | 452 | 232 |
| paraphrase-multilingual-mpnet-base-v2@128 | 5165 | 0.581 | 0.696 | 0.450 | 0.614 | **0.589** | 0.470 | 0.358 | 0.00 | 393 | 120 |
| paraphrase-multilingual-mpnet-base-v2@128+bm25@english | 5165 | 0.919 | 0.821 | 0.500 | 0.868 | **0.793** | 0.703 | 0.556 | 0.00 | 394 | 172 |
| paraphrase-multilingual-mpnet-base-v2@128+bm25@french | 5165 | 0.887 | 0.857 | 0.617 | 0.868 | **0.818** | 0.720 | 0.551 | 0.00 | 394 | 182 |
| paraphrase-multilingual-mpnet-base-v2@128+bm25@unstemmed | 5165 | 0.935 | 0.857 | 0.383 | 0.845 | **0.771** | 0.681 | 0.554 | 0.00 | 394 | 188 |
| paraphrase-multilingual-mpnet-base-v2@128+minicoil-v1 | 5165 | 0.887 | 0.804 | 0.483 | 0.845 | **0.771** | 0.672 | 0.538 | 0.00 | 504 | 290 |
| paraphrase-multilingual-mpnet-base-v2@512 | 2097 | 0.581 | 0.393 | 0.200 | 0.441 | **0.411** | 0.333 | 0.243 | 0.00 | 627 | 107 |
| paraphrase-multilingual-mpnet-base-v2@512+bm25@english | 2097 | 0.903 | 0.625 | 0.367 | 0.668 | **0.648** | 0.542 | 0.441 | 0.00 | 628 | 157 |
| paraphrase-multilingual-mpnet-base-v2@512+bm25@french | 2097 | 0.935 | 0.661 | 0.400 | 0.691 | **0.677** | 0.561 | 0.465 | 0.00 | 628 | 171 |
| paraphrase-multilingual-mpnet-base-v2@512+bm25@unstemmed | 2097 | 0.935 | 0.679 | 0.267 | 0.673 | **0.646** | 0.533 | 0.445 | 0.00 | 628 | 176 |
| paraphrase-multilingual-mpnet-base-v2@512+minicoil-v1 | 2097 | 0.887 | 0.607 | 0.383 | 0.664 | **0.642** | 0.535 | 0.441 | 0.00 | 800 | 254 |
| potion-multilingual-128M@512 | 2100 | 0.871 | 0.554 | 0.400 | 0.636 | **0.622** | 0.524 | 0.376 | 0.00 | 2 | 8 |
| potion-multilingual-128M@512+bm25@english | 2100 | 0.984 | 0.714 | 0.400 | 0.777 | **0.731** | 0.639 | 0.519 | 0.00 | 2 | 74 |
| potion-multilingual-128M@512+bm25@french | 2100 | 0.968 | 0.714 | 0.517 | 0.795 | **0.759** | 0.679 | 0.532 | 0.00 | 2 | 88 |
| potion-multilingual-128M@512+bm25@unstemmed | 2100 | 0.984 | 0.768 | 0.367 | 0.777 | **0.734** | 0.661 | 0.507 | 0.00 | 2 | 88 |
| potion-multilingual-128M@512+minicoil-v1 | 2100 | 0.984 | 0.696 | 0.350 | 0.786 | **0.720** | 0.649 | 0.509 | 0.00 | 162 | 186 |

*points*: chunks in the collection. *none empty*: the share of no-answer questions that return
nothing — 0 for every setup, as no cut is applied here (below). *index s*: embedding the corpus,
dense and sparse. *query ms*: median, a query's embedding and its search.

**The gate against BM25** — §3.9: superior on French questions on English text (the interval's lower
bound above 0), not inferior on the two same-language buckets pooled (above −0.15). Recall@10,
setup − BM25, paired bootstrap, 95%:

| Setup | fr-en (superior: low > 0) | fr-fr + en-en (not inferior: low > −0.15) | gate |
|---|---|---|---|
| multilingual-e5-large@512 | +0.583 [+0.450, +0.717] | +0.000 [-0.076, +0.076] | pass |
| multilingual-e5-large@512+bm25@english | +0.533 [+0.400, +0.667] | +0.042 [-0.017, +0.102] | pass |
| multilingual-e5-large@512+bm25@french | +0.617 [+0.467, +0.767] | +0.059 [+0.017, +0.110] | pass |
| multilingual-e5-large@512+bm25@unstemmed | +0.500 [+0.350, +0.650] | +0.068 [+0.017, +0.119] | pass |
| multilingual-e5-large@512+minicoil-v1 | +0.533 [+0.383, +0.683] | +0.042 [-0.017, +0.102] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@128 | +0.417 [+0.267, +0.567] | -0.263 [-0.373, -0.153] | fail |
| paraphrase-multilingual-MiniLM-L12-v2@128+bm25@english | +0.417 [+0.267, +0.567] | +0.017 [-0.059, +0.093] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@128+bm25@french | +0.500 [+0.350, +0.650] | -0.008 [-0.076, +0.059] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@128+bm25@unstemmed | +0.400 [+0.250, +0.550] | +0.034 [-0.034, +0.102] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@128+minicoil-v1 | +0.400 [+0.267, +0.550] | -0.017 [-0.093, +0.059] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@512 | +0.183 [+0.067, +0.317] | -0.508 [-0.627, -0.390] | fail |
| paraphrase-multilingual-MiniLM-L12-v2@512+bm25@english | +0.300 [+0.167, +0.450] | -0.136 [-0.246, -0.034] | fail |
| paraphrase-multilingual-MiniLM-L12-v2@512+bm25@french | +0.383 [+0.233, +0.533] | -0.102 [-0.203, -0.008] | fail |
| paraphrase-multilingual-MiniLM-L12-v2@512+bm25@unstemmed | +0.267 [+0.133, +0.417] | -0.102 [-0.203, -0.008] | fail |
| paraphrase-multilingual-MiniLM-L12-v2@512+minicoil-v1 | +0.250 [+0.133, +0.383] | -0.186 [-0.305, -0.068] | fail |
| paraphrase-multilingual-mpnet-base-v2@128 | +0.433 [+0.300, +0.567] | -0.254 [-0.364, -0.144] | fail |
| paraphrase-multilingual-mpnet-base-v2@128+bm25@english | +0.483 [+0.350, +0.617] | -0.017 [-0.093, +0.059] | pass |
| paraphrase-multilingual-mpnet-base-v2@128+bm25@french | +0.600 [+0.467, +0.733] | -0.017 [-0.085, +0.051] | pass |
| paraphrase-multilingual-mpnet-base-v2@128+bm25@unstemmed | +0.367 [+0.233, +0.517] | +0.008 [-0.059, +0.076] | pass |
| paraphrase-multilingual-mpnet-base-v2@128+minicoil-v1 | +0.467 [+0.333, +0.600] | -0.042 [-0.119, +0.034] | pass |
| paraphrase-multilingual-mpnet-base-v2@512 | +0.183 [+0.067, +0.317] | -0.398 [-0.517, -0.280] | fail |
| paraphrase-multilingual-mpnet-base-v2@512+bm25@english | +0.350 [+0.183, +0.517] | -0.119 [-0.220, -0.017] | fail |
| paraphrase-multilingual-mpnet-base-v2@512+bm25@french | +0.383 [+0.217, +0.550] | -0.085 [-0.169, +0.000] | fail |
| paraphrase-multilingual-mpnet-base-v2@512+bm25@unstemmed | +0.250 [+0.117, +0.400] | -0.076 [-0.169, +0.008] | fail |
| paraphrase-multilingual-mpnet-base-v2@512+minicoil-v1 | +0.367 [+0.217, +0.533] | -0.136 [-0.246, -0.034] | fail |
| potion-multilingual-128M@512 | +0.383 [+0.267, +0.500] | -0.169 [-0.263, -0.085] | fail |
| potion-multilingual-128M@512+bm25@english | +0.383 [+0.267, +0.500] | -0.034 [-0.093, +0.025] | pass |
| potion-multilingual-128M@512+bm25@french | +0.500 [+0.367, +0.633] | -0.042 [-0.110, +0.017] | pass |
| potion-multilingual-128M@512+bm25@unstemmed | +0.350 [+0.233, +0.483] | -0.008 [-0.068, +0.051] | pass |
| potion-multilingual-128M@512+minicoil-v1 | +0.333 [+0.217, +0.450] | -0.042 [-0.110, +0.017] | pass |

**Hybrid against dense alone** — §3.6: superior on the identifiers, not inferior on the three other
buckets pooled (above −0.15). Recall@10, hybrid − its dense setup:

| Hybrid | identifiers (superior) | three other buckets (not inferior, −0.15) | verdict |
|---|---|---|---|
| multilingual-e5-large@512+bm25@english | +0.041 [-0.018, +0.105] | +0.011 [-0.039, +0.062] | fail |
| multilingual-e5-large@512+bm25@french | +0.073 [+0.014, +0.141] | +0.051 [-0.006, +0.107] | pass |
| multilingual-e5-large@512+bm25@unstemmed | +0.045 [-0.009, +0.109] | +0.017 [-0.039, +0.073] | fail |
| multilingual-e5-large@512+minicoil-v1 | +0.041 [-0.018, +0.105] | +0.011 [-0.039, +0.056] | fail |
| paraphrase-multilingual-MiniLM-L12-v2@128+bm25@english | +0.232 [+0.150, +0.318] | +0.185 [+0.118, +0.258] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@128+bm25@french | +0.250 [+0.164, +0.341] | +0.197 [+0.129, +0.264] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@128+bm25@unstemmed | +0.236 [+0.159, +0.323] | +0.191 [+0.118, +0.270] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@128+minicoil-v1 | +0.218 [+0.136, +0.309] | +0.157 [+0.084, +0.230] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@512+bm25@english | +0.236 [+0.164, +0.318] | +0.287 [+0.202, +0.376] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@512+bm25@french | +0.318 [+0.227, +0.414] | +0.337 [+0.247, +0.433] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@512+bm25@unstemmed | +0.277 [+0.195, +0.368] | +0.298 [+0.213, +0.382] | pass |
| paraphrase-multilingual-MiniLM-L12-v2@512+minicoil-v1 | +0.268 [+0.182, +0.359] | +0.236 [+0.157, +0.320] | pass |
| paraphrase-multilingual-mpnet-base-v2@128+bm25@english | +0.255 [+0.168, +0.350] | +0.174 [+0.101, +0.247] | pass |
| paraphrase-multilingual-mpnet-base-v2@128+bm25@french | +0.255 [+0.164, +0.355] | +0.213 [+0.146, +0.287] | pass |
| paraphrase-multilingual-mpnet-base-v2@128+bm25@unstemmed | +0.232 [+0.155, +0.323] | +0.152 [+0.073, +0.236] | pass |
| paraphrase-multilingual-mpnet-base-v2@128+minicoil-v1 | +0.232 [+0.155, +0.318] | +0.152 [+0.073, +0.230] | pass |
| paraphrase-multilingual-mpnet-base-v2@512+bm25@english | +0.227 [+0.141, +0.318] | +0.242 [+0.163, +0.326] | pass |
| paraphrase-multilingual-mpnet-base-v2@512+bm25@french | +0.250 [+0.159, +0.341] | +0.275 [+0.185, +0.365] | pass |
| paraphrase-multilingual-mpnet-base-v2@512+bm25@unstemmed | +0.232 [+0.150, +0.323] | +0.236 [+0.157, +0.320] | pass |
| paraphrase-multilingual-mpnet-base-v2@512+minicoil-v1 | +0.223 [+0.141, +0.309] | +0.236 [+0.163, +0.315] | pass |
| potion-multilingual-128M@512+bm25@english | +0.141 [+0.050, +0.236] | +0.090 [+0.045, +0.140] | pass |
| potion-multilingual-128M@512+bm25@french | +0.159 [+0.077, +0.245] | +0.124 [+0.073, +0.180] | pass |
| potion-multilingual-128M@512+bm25@unstemmed | +0.141 [+0.059, +0.232] | +0.096 [+0.039, +0.152] | pass |
| potion-multilingual-128M@512+minicoil-v1 | +0.150 [+0.064, +0.245] | +0.067 [+0.011, +0.124] | pass |

#### What the numbers decide

- **The default model is `multilingual-e5-large`, at 512 tokens.** Recall@10 0.807 dense alone, the
  best by far: every other dense setup is below it, significantly — MiniLM at 128 by −0.233
  [−0.293, −0.174], mpnet at 128 by −0.219 [−0.292, −0.149], potion by −0.186 [−0.253, −0.120]. No
  tie to break. Its query embeds in 82 ms (median, 4 threads; 93 ms on all 16), p90 99 ms, under
  the 100 ms of §3.6 on this machine; on CI's runner, unmeasured — the `memory-bench` workflow
  measures it once it is on `main`.
- **The two paraphrase models lose at 512 tokens**: 0.323 and 0.411 against 0.575 and 0.589 at 128,
  the window they were trained on. fastembed 0.9.1 truncates them at 128 by its own configuration;
  the engine sets the truncation to the window it is given.
- **Every setup that passes the gate is hybrid, but one**: e5 alone passes it — +0.583 on French
  questions on English text, +0.000 [−0.076, +0.076] on the same-language buckets. The other models
  pass only with a sparse encoder: alone, BM25 beats them on text in the question's language.
- **Hybrid's verdict, with e5: BM25 with the French stemmer passes the test of §3.6** — +0.073
  [+0.014, +0.141] on the identifiers, +0.051 [−0.006, +0.107] on the rest —, and is the best setup
  measured: recall@10 0.866, +0.059 [+0.017, +0.102] over e5 alone on every question. The English
  stemmer, no stemmer and miniCOIL do not pass: their gain on the identifiers, +0.04, holds zero.
  Three stemmers were tried: with the interval widened for three comparisons (98.3%), the French
  stemmer's lower bound is +0.000. *Left to the maintainer*: hybrid on, with BM25's French stemmer
  — what the rule gives, and the recommendation — or off, the margin being that thin.
- **miniCOIL, the control**, never beats BM25 with the English stemmer, and costs the most per query.
- **The cost of e5**: embedding the corpus took 2,117 s here — about one second per 512-token chunk
  on 16 cores — against 175 s for MiniLM at 128 and 2 s for potion. A workspace of 8,700 chunks at
  512, as one measured in review, would take over two hours to index the first time. The rule of
  §3.6 weighs recall and a query's time, not the first indexing: a decision for the maintainer to
  weigh, not one the bench takes.

#### The bucket sizes, again

§3.9's simulation, run again with e5's own numbers — its recall@10 on the identifiers, 0.832, and
the agreement measured between it and each hybrid (0.69 to 0.76) — for hybrid's test on the
identifiers, an effect of 20 points at 80% power: 30 to 35 questions. The gold set holds 55.

#### The cut — §3.7

On e5 with BM25's French stemmer, its chunks' numbers recorded at a depth of 50: precision and
recall of the sections the cut keeps, and the share of no-answer questions left empty. e5's
cosines sit in a narrow band, 0.80 to 0.88: *t* moves by hundredths. The sparse scores' quantiles
over every hit — p10 4.0, p25 5.95, median 8.92, p75 12.32, p90 16.46 — give *s*.

| t | r | s | precision | recall | no answer left empty |
|---|---|---|---|---|---|
| 0.82 | 0 | — | 0.276 | 0.734 | 0.312 |
| 0.83 | 0 | — | 0.445 | 0.649 | 0.562 |
| 0.84 | 0 | — | 0.624 | 0.500 | 0.875 |
| 0.85 | 0 | — | 0.734 | 0.339 | 1.000 |
| 0.86 | 0 | — | 0.867 | 0.215 | 1.000 |
| 0.82 | 3 | 8.92 | 0.102 | 0.832 | 0.000 |
| 0.84 | 3 | 8.92 | 0.184 | 0.736 | 0.062 |
| 0.86 | 3 | 8.92 | 0.210 | 0.628 | 0.062 |
| 0.82 | 3 | 16.46 | 0.163 | 0.811 | 0.250 |
| 0.84 | 3 | 16.46 | 0.356 | 0.679 | 0.688 |
| 0.86 | 3 | 16.46 | 0.433 | 0.538 | 0.812 |
| 0.84 | 3 | ≥ 8.92 and ≥ 0.5 × the best | 0.199 | 0.729 | 0.062 |
| 0.84 | 3 | ≥ 8.92 and ≥ 0.8 × the best | 0.261 | 0.693 | 0.062 |
| 0.86 | 3 | ≥ 8.92 and ≥ 0.8 × the best | 0.317 | 0.568 | 0.062 |

- **The cosine alone separates well, in a narrow band**: at *t* = 0.84, precision 0.624, recall
  0.500, and 7 of 8 no-answer questions left empty; at 0.83, 0.445, 0.649, and 4.5 of 8.
- **The sparse branch adds recall and costs precision**: *r* = 3 with *s* = 8.92 adds 0.24 of
  recall at *t* = 0.84, and leaves almost no no-answer question empty — 0.06. With *s* = 16.46, the p90, it adds 0.18,
  and keeps 0.69 of them empty.
- **The relative cut**, with the absolute floor under it (§3.7), never left more no-answer questions
  empty than the floor alone, and traded recall for precision, as a higher *s* does. #39 chooses from
  these curves; the bench gives no default.

#### The drift — a second corpus beside it

The same setup, e5 with BM25's French stemmer, indexed again with a second corpus beside the gold
one in its collection: the descriptions of the bench's own dependencies, as their packages carry
them — 600 sections, 658 chunks, 31% more points, none an answer.

| Collection | recall@10 | sparse scores p10 / p50 / p90 | *t* 0.84, *r* 3, *s* 16.46: P / R / empty | *s* ≥ 8.92 and ≥ 0.8 × the best: P / R / empty |
|---|---|---|---|---|
| the gold corpus alone | 0.866 | 4.00 / 8.92 / 16.46 | 0.356 / 0.679 / 0.688 | 0.261 / 0.693 / 0.062 |
| with the second corpus | 0.866 | 4.49 / 9.76 / 18.05 | 0.322 / 0.682 / 0.438 | 0.260 / 0.689 / 0.000 |

- **Recall does not move** — +0.000 [+0.000, +0.000]: the second corpus answers nothing, and the
  fusion keeps it out of the first ten.
- **The sparse scores move with the collection**, by about a tenth for 31% more points: every IDF
  grows. An absolute *s* tuned on one collection keeps more on a larger one — at 16.46, the
  no-answer questions left empty fall from 0.69 to 0.44.
- **The relative cut moves less** on precision and recall, as §3.7 expected, but its absolute floor
  moves like any *s*. #39 sets *s* knowing it holds for one collection on one machine.

#### What was checked of §3.5

- **Embedded mode answers a batch with filters as the server does**: the contract suite passes in
  memory, embedded, and against a qdrant 1.20.2 server.
- **qdrant applies the IDF at query time, from the whole collection**: a filtered search scores a
  point as an unfiltered one does, and one point more moves every score. The collection's size is
  the number of points holding a sparse vector, not every point.
- **qdrant does not match a boolean with an integer**, in memory as on a server, and its `MatchAny`
  takes no booleans: the backend writes one condition per value.
