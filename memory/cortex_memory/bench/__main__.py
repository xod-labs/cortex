"""`python -m cortex_memory.bench`, from `memory/` — the bench of ADR-016 §3.9.

    check               both question sets hold their rules: every key a section, the gold set's sizes
    run [--json FILE]   the three baselines, per bucket; FILE gets the numbers, timings apart
    size                each bucket's size, from BM25's numbers, by simulating the gate's tests
    answers             the answers level — by hand, with a model endpoint (answers.py)
    models [--json F]   the real setups — models, windows, sparse encoders — against BM25 (sweep.py);
                        --holdout asks the held-out questions, which confirm a choice, never make one
    decide F            what F's numbers decide: the default, hybrid, the sizes again, the cut
    drift SETUP         a setup alone, then with a second corpus beside it in its collection
    follow              one model, its time told against the default's on the same machine (follow.py)
    table               several `follow` results in one table, beside the numbers recorded
    plan                the models a run of the `memory-bench` workflow measures, as its matrix
    dropped [--model M] what a dropped model gives back to the system (dropped.py)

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

try:
    import cortex_core  # noqa: F401
except ImportError:                       # a checkout with nothing installed: the core is beside
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "core"))

from .answers import Settings, http_chat, run_answers
from .corpus import load_corpus
from .gold import BUCKETS, check_gold, check_holdout, load_gold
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


def _load(root: Path, questions: str = "gold.jsonl"):
    return load_corpus(root), load_gold(root / "memory" / "bench" / questions)


def baselines(root: Path, questions: str = "gold.jsonl") -> Dict[str, Scores]:
    sections, questions = _load(root, questions)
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
    held = load_gold(root / "memory" / "bench" / "holdout.jsonl")
    for error in check_holdout(held, questions, sections):
        errors.append(error)
        print(f"holdout: {error}", file=sys.stderr)
    counts = {b: sum(q.bucket == b for q in questions) for b in (*BUCKETS, "none")}
    print(f"{len(sections)} sections; questions per bucket: {counts}; {len(held)} held out")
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


def cmd_models(root: Path, json_out: Optional[Path], cache: Optional[str], only: Sequence[str],
               holdout: bool = False) -> int:
    from . import sweep
    name = "holdout.jsonl" if holdout else "gold.jsonl"
    sections, questions = _load(root, name)
    base = baselines(root, name)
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


def _mean(values: Dict[str, float]) -> float:
    return sum(values.values()) / len(values)


def _interval(found) -> str:
    return "{:+.3f} [{:+.3f}, {:+.3f}]".format(*found)


def _print_cuts(rows: List[dict]) -> None:
    print("| t | r | s | precision | recall | no answer left empty |\n|---|---|---|---|---|---|")
    for row in rows:
        s = "—" if not row["r"] else f"≥ {row['s']:.2f}"
        s += f" and ≥ {row['relative']} × the best" if row.get("relative") else ""
        print(f"| {row['t']} | {row['r']} | {s} | {row['precision']:.3f} | {row['recall']:.3f} "
              f"| {row['empty_on_none']:.3f} |")


def _print_choice(results: Dict[str, dict], questions) -> None:
    from . import sweep
    choice = sweep.choose(results, questions)
    print(f"\nThe default dense setup: {choice['chosen']}. The best: {choice['best']}, "
          f"{choice['mean'][choice['best']]:.3f}; not told from it: {', '.join(choice['tied'])}.")
    ids = by_bucket(questions)["all"]
    for name in choice["mean"]:
        if name != choice["best"]:
            found = sweep.compare(results[choice["best"]]["recall10"], results[name]["recall10"], ids)
            print(f"{name} - {choice['best']}, recall@10, all: {_interval(found)}")
    print("\n| Test, again | p | agreement | n | power | gold set |\n|---|---|---|---|---|---|")
    for row in sweep.resize(results, choice["chosen"], questions):
        print(f"| {row['test']} | {row['p']:.3f} | {row['coupling']:.2f} | {row['n']} | {row['power']:.2f} "
              f"| {row['have']} |")


def cmd_decide(root: Path, file: Path, setup: str, ts: Optional[Sequence[float]], holdout: bool = False) -> int:
    from . import sweep
    name = "holdout.jsonl" if holdout else "gold.jsonl"
    questions = _load(root, name)[1]
    results = json.loads(file.read_text(encoding="utf-8"))
    if any(not set(by_bucket(questions)["all"]) <= set(raw["recall10"]) for raw in results.values()):
        print(f"{file} was not measured on every question of {name}", file=sys.stderr)
        return 2
    rep = sweep.report(results, baselines(root, name), questions)
    print("| Setup | fr-en | fr-fr + en-en | gate |\n|---|---|---|---|")
    for name, row in rep["gates"].items():
        print(f"| {name} | {_interval(row['fr-en'])} | {_interval(row['same-language'])} "
              f"| {'pass' if row['passes'] else 'fail'} |")
    print("\n| Hybrid | identifiers | three other buckets | verdict |\n|---|---|---|---|")
    for name, row in rep["hybrid"].items():
        print(f"| {name} | {_interval(row['identifiers'])} | {_interval(row['others'])} "
              f"| {'pass' if row['passes'] else 'fail'} |")
    if all(raw["sparse"] for raw in results.values()):                # made with --only: there is no default to choose
        print("\nNo dense setup in this file: neither a default nor the sizes again.")
    else:
        _print_choice(results, questions)
    setup = setup or max(results, key=lambda name: _mean(results[name]["recall10"]))
    scores = sweep.sparse_quantiles(results[setup], questions)
    print(f"\nThe cut, on {setup}. Its sparse scores, p10 / p25 / p50 / p75 / p90: "
          f"{' / '.join(f'{s:.2f}' for s in scores) or 'none'}\n")
    _print_cuts(sweep.cuts(results[setup], questions, scores, ts or sweep.T_GRID))
    return 0


def cmd_drift(root: Path, name: str, cache: Optional[str], ts: Optional[Sequence[float]]) -> int:
    from . import sweep
    named = {s.name: s for s in sweep.setups()}
    if name not in named:
        print(f"no setup {name!r}, among {', '.join(named)}", file=sys.stderr)
        return 2
    sections, questions = _load(root)
    alone, beside = sweep.drift(named[name], sections, questions, cache=cache).items()
    scale = sweep.sparse_quantiles(alone[1], questions)              # a cut set on the first, kept on the second
    for label, raw in (alone, beside):
        scores = sweep.sparse_quantiles(raw, questions)
        print(f"\n{name}, {label}: {raw['points']} points, recall@10 {_mean(raw['recall10']):.3f}; sparse "
              f"scores, p10 / p25 / p50 / p75 / p90: {' / '.join(f'{s:.2f}' for s in scores) or 'none'}\n")
        _print_cuts(sweep.cuts(raw, questions, scale, ts or sweep.T_GRID))
    found = sweep.compare(alone[1]["recall10"], beside[1]["recall10"], by_bucket(questions)["all"])
    print(f"\n{beside[0]} - {alone[0]}, recall@10, all: {_interval(found)}")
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
    decide = sub.add_parser("decide")
    decide.add_argument("file", type=Path)
    decide.add_argument("--setup", default="", help="the setup to cut; default the best on recall@10")
    for command in (models, decide):
        command.add_argument("--holdout", action="store_true", help="the held-out questions, not the gold set's")
    drift = sub.add_parser("drift")
    drift.add_argument("setup")
    drift.add_argument("--models", default=os.environ.get("CORTEX_MEMORY_MODELS"))
    dropped = sub.add_parser("dropped")
    dropped.add_argument("--model", default="")
    dropped.add_argument("--models", default=os.environ.get("CORTEX_MEMORY_MODELS"))
    for command in (decide, drift):
        command.add_argument("--t", nargs="+", type=float, help="the cosines to cut at; default 0.30 to 0.95")
    from . import follow
    follow.arguments(sub)
    args = parser.parse_args(argv)
    if args.command in follow.COMMANDS:
        return follow.COMMANDS[args.command](ROOT, args)
    if args.command == "dropped":
        from .dropped import cmd_dropped
        return cmd_dropped(args.model, args.models)
    if args.command == "check":
        return cmd_check(ROOT)
    if args.command == "run":
        return cmd_run(ROOT, args.json)
    if args.command == "size":
        return cmd_size(ROOT)
    if args.command == "models":
        return cmd_models(ROOT, args.json, args.models, args.only, args.holdout)
    if args.command == "decide":
        return cmd_decide(ROOT, args.file, args.setup, args.t, args.holdout)
    if args.command == "drift":
        return cmd_drift(ROOT, args.setup, args.models, args.t)
    return cmd_answers(ROOT)


if __name__ == "__main__":
    sys.exit(main())
