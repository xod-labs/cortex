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
in phase 4; the real models run in phase 3.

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
