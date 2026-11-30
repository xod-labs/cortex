"""`python -m cortex_memory.bench`, from `memory/` — the bench of ADR-016 §3.9.

    check               the gold set holds its rules: every key a section, the buckets' sizes
    run [--json FILE]   the three baselines, per bucket; FILE gets the numbers, timings apart
    size                each bucket's size, from BM25's numbers, by simulating the gate's tests
    answers             the answers level — by hand, with a model endpoint (answers.py)
    models [--json F]   the real setups — models, windows, sparse encoders — against BM25 (sweep.py)

The command `cortex-memory bench` takes this over in phase 4.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .answers import Settings, http_chat, run_answers
from .corpus import load_corpus
from .gold import BUCKETS, check_gold, load_gold
from .metrics import paired_bootstrap, size_for
from .retrievers import BM25, Perfect, StemMatch
from .run import Scores, by_bucket, measure, summary

ROOT = Path(__file__).resolve().parents[3]
BENCH = ROOT / "memory" / "bench"

# The effects the gate's tests are sized for (§3.9): 20 points of superiority on French
# questions on English text, and of hybrid over dense on the identifiers; no loss on the two
# same-language buckets taken together, with a margin of 15 points.
EFFECT = 0.20
MARGIN = -0.15
POWER = 0.8


def _load(root: Path):
    sections = load_corpus(root)
    questions = load_gold(root / "memory" / "bench" / "gold.jsonl")
    return sections, questions


def baselines(root: Path) -> Dict[str, Scores]:
    sections, questions = _load(root)
    out: Dict[str, Scores] = {}
    start = time.perf_counter()
    stem = StemMatch(sections)
    out["stem"] = measure("stem", stem, questions, time.perf_counter() - start)
    start = time.perf_counter()
    bm25 = BM25(sections)
    out["bm25"] = measure("bm25", bm25, questions, time.perf_counter() - start)
    gold = {w: q.gold for q in questions for w in q.wordings}
    out["perfect"] = measure("perfect", Perfect(gold), questions)
    return out


def _table(results: Dict[str, Scores], groups) -> str:
    lines = ["| Retriever | Bucket | n | recall@5 | recall@10 | MRR | wording gap |",
             "|---|---|---|---|---|---|---|"]
    for name, scores in results.items():
        s = summary(scores, groups)
        for group in (*BUCKETS, "all"):
            row = s[group]
            lines.append(f"| {name} | {group} | {row['n']} | {row['recall@5']:.3f} | {row['recall@10']:.3f} "
                         f"| {row['mrr']:.3f} | {row['wording_gap']:.3f} |")
    return "\n".join(lines)


def cmd_check(root: Path) -> int:
    sections, questions = _load(root)
    errors = check_gold(questions, sections)
    for error in errors:
        print(error, file=sys.stderr)
    counts = {b: sum(q.bucket == b for q in questions) for b in (*BUCKETS, "none")}
    print(f"{len(sections)} sections; questions per bucket: {counts}")
    return 1 if errors else 0


def cmd_run(root: Path, json_out: Optional[Path]) -> int:
    results = baselines(root)
    _, questions = _load(root)
    groups = by_bucket(questions)
    print(_table(results, groups))
    for name, scores in results.items():
        none = summary(scores, groups)["none"]
        times = sorted(scores.query_ms)
        median = times[len(times) // 2] if times else 0.0
        print(f"{name}: {none['n']} questions with no answer, {none['empty']:.3f} left empty; "
              f"index {scores.index_s:.2f} s, median query {median:.2f} ms")
    ids = groups["all"]
    diff, low, high = paired_bootstrap([results["stem"].recall10[i] for i in ids],
                                       [results["bm25"].recall10[i] for i in ids])
    print(f"bm25 - stem, recall@10, all: {diff:+.3f} [{low:+.3f}, {high:+.3f}]")
    if json_out:
        numbers = {name: {"recall@5": s.recall5, "recall@10": s.recall10, "mrr": s.mrr,
                          "empty_on_none": s.empty_on_none} for name, s in results.items()}
        json_out.write_text(json.dumps(numbers, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return 0


def sizes(results: Dict[str, Scores], questions) -> List[Dict[str, object]]:
    groups = by_bucket(questions)
    bm25 = summary(results["bm25"], groups)
    rows = []
    p = bm25["fr-en"]["recall@10"]
    n, achieved = size_for(p, EFFECT, margin=0.0, target=POWER)
    rows.append({"test": "superiority over BM25, fr-en", "bucket": "fr-en", "p": p, "n": n, "power": achieved})
    p = bm25["identifiers"]["recall@10"]
    n, achieved = size_for(p, EFFECT, margin=0.0, target=POWER)
    rows.append({"test": "hybrid over dense, identifiers", "bucket": "identifiers", "p": p, "n": n, "power": achieved})
    pooled = [*groups["fr-fr"], *groups["en-en"]]
    p = sum(results["bm25"].recall10[i] for i in pooled) / len(pooled)
    n, achieved = size_for(p, 0.0, margin=MARGIN, target=POWER, floor=50, step=10)
    rows.append({"test": "non-inferiority, fr-fr + en-en pooled", "bucket": "fr-fr, en-en",
                 "p": p, "n": n, "power": achieved, "per_bucket": math.ceil(n / 2)})
    return rows


def cmd_size(root: Path) -> int:
    results = baselines(root)
    _, questions = _load(root)
    print("| Test | Bucket | BM25 recall@10 | n | power |")
    print("|---|---|---|---|---|")
    for row in sizes(results, questions):
        n = f"{row['n']} ({row['per_bucket']} each)" if "per_bucket" in row else str(row["n"])
        print(f"| {row['test']} | {row['bucket']} | {row['p']:.3f} | {n} | {row['power']:.2f} |")
    return 0


def cmd_answers(root: Path) -> int:
    settings = Settings.from_env()
    sections, questions = _load(root)
    rubric = (BENCH / "rubric.md").read_text(encoding="utf-8")
    results = run_answers(questions, sections, BM25(sections), rubric, settings, http_chat(settings))
    print(json.dumps({"answerer": settings.answerer, "judge": settings.judge, "runs": 3,
                      "scores": results}, indent=1, sort_keys=True))
    return 0


def cmd_models(root: Path, json_out: Optional[Path], cache: Optional[str], only: Sequence[str]) -> int:
    from . import sweep
    sections, questions = _load(root)
    base = baselines(root)
    results = sweep.run(sections, questions, cache=cache, only=only, log=lambda m: print(m, flush=True))
    groups = by_bucket(questions)
    rep = sweep.report(results, base, questions)
    print("| Setup | " + " | ".join(f"{b} r@10" for b in (*BUCKETS, "all")) + " | gate |")
    print("|---|" + "---|" * (len(BUCKETS) + 2))
    for name, row in rep["setups"].items():
        cells = " | ".join(f"{row['summary'][b]['recall@10']:.3f}" for b in (*BUCKETS, "all"))
        print(f"| {name} | {cells} | {'pass' if rep['gates'][name]['passes'] else 'fail'} |")
    if json_out:
        sweep.write_json(json_out, results)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cortex_memory.bench", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    run = sub.add_parser("run")
    run.add_argument("--json", type=Path)
    sub.add_parser("size")
    sub.add_parser("answers")
    models = sub.add_parser("models")
    models.add_argument("--json", type=Path)
    models.add_argument("--models", default=os.environ.get("CORTEX_MEMORY_MODELS"))
    models.add_argument("--only", nargs="*", default=[])
    args = parser.parse_args(argv)
    if args.command == "check":
        return cmd_check(ROOT)
    if args.command == "run":
        return cmd_run(ROOT, args.json)
    if args.command == "size":
        return cmd_size(ROOT)
    if args.command == "models":
        return cmd_models(ROOT, args.json, args.models, args.only)
    return cmd_answers(ROOT)


if __name__ == "__main__":
    sys.exit(main())
