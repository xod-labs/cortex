"""``cortex-memory`` — the memory engine's command (ADR-016 §3.8).

    cortex-memory index [--rebuild] [--drop-stale] [--drop-source ID] [--docs …] [--source …]
    cortex-memory search QUERY [--limit N] [--layer …] [--service …] [--class …] [--json]
    cortex-memory status [--json]
    cortex-memory serve [--host H] [--port P]
    cortex-memory mcp
    cortex-memory bench …

Every setting is an environment variable with a flag of the same name — but for the tokens and
keys, read from their variable or the file their ``_FILE`` variable names.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional, Sequence

from . import __version__
from .client import ClientError, connect
from .engine import report_lines
from .settings import SETTINGS, SettingsError, client_embedder_settings, load

LAYERS = ("spec", "team", "service", "developer", "docs")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cortex-memory", description="The memory engine of Cortex (ADR-016).")
    parser.add_argument("--version", action="version", version=f"cortex-memory {__version__}")
    for attr, _, flag, help_text in SETTINGS:
        if attr in ("docs", "sources"):
            continue                                  # repeatable, on the commands that read them
        parser.add_argument(flag, dest=attr, help=help_text)
    sub = parser.add_subparsers(dest="command", required=True)

    index = sub.add_parser("index", help="index the sources of the project at the working directory")
    index.add_argument("--rebuild", action="store_true", help="drop the sources' points first, and index them again")
    index.add_argument("--drop-stale", action="store_true",
                       help="remove what no checkout of this machine still reads, and other models' collections")
    index.add_argument("--drop-source", metavar="ID", help="remove a source's points (on a server, with the index token)")
    index.add_argument("--docs", action="append", help="a docs root, for a local index; repeatable")
    index.add_argument("--source", dest="sources", action="append", help="a checkout added to the project's sources")

    search = sub.add_parser("search", help="search the project's sources by meaning")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=8)
    search.add_argument("--layer", action="append", choices=LAYERS, default=[])
    search.add_argument("--service", action="append", default=[], help="a service's alias")
    search.add_argument("--class", dest="classes", action="append", choices=("cascade", "docs"), default=[])
    search.add_argument("--json", action="store_true")
    search.add_argument("--source", dest="sources", action="append")

    status = sub.add_parser("status", help="collections, models, points per source and class, the service")
    status.add_argument("--json", action="store_true")
    status.add_argument("--source", dest="sources", action="append")

    serve = sub.add_parser("serve", help="run the service in the foreground — the image's command")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int)

    sub.add_parser("mcp", help="the agent's tools over stdio, relayed to the service")
    sub.add_parser("bench", help="the bench (§3.9); its own arguments follow", add_help=False)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "bench" in argv:                       # the bench parses its own arguments
        position = argv.index("bench")
        if all(a.startswith("-") for a in argv[:position]):
            from .bench.__main__ import main as bench
            return bench(argv[position + 1:])
    args = _parser().parse_args(argv)
    flags = {attr: getattr(args, attr, None) for attr, *_ in SETTINGS}
    try:
        settings = load(flags=flags)
    except SettingsError as error:
        print(f"cortex-memory: {error}", file=sys.stderr)
        return 2
    try:
        if args.command == "serve":
            from .service import serve
            return serve(settings, host=args.host, port=args.port)
        if args.command == "mcp":
            from .relay import run
            return run(settings, Path.cwd())
        if settings.url:
            refused = client_embedder_settings(settings)
            if refused:
                print(f"cortex-memory: {', '.join(refused)} set while CORTEX_MEMORY_URL names a server: its "
                      "embedder is the server's — run `cortex-memory status` to see its model", file=sys.stderr)
                return 2
        return {"index": cmd_index, "search": cmd_search, "status": cmd_status}[args.command](settings, args)
    except ClientError as error:
        print(f"cortex-memory: {error}", file=sys.stderr)
        return 1


def echo(line: str) -> None:
    print(line, flush=True)


def cmd_index(settings, args) -> int:
    from .push import push_source, resolve, wire
    client = connect(settings)
    if args.drop_source:
        result = client.request("POST", "/v1/drop", {"source": args.drop_source}, index=True)
        echo(f"{result['source']}: {result['points']} points removed")
        return 0
    if args.drop_stale:
        result = client.request("POST", "/v1/drop-stale", {}, index=True)
        for kind in ("checkouts", "sources", "collections"):
            for item in result[kind]:
                echo(f"dropped {kind[:-1]}: {item}")
        if not any(result.values()):
            echo("nothing stale")
        return 0
    root, items = resolve(Path.cwd(), settings.sources)
    if settings.url:
        if settings.docs is not None:
            print("cortex-memory: --docs and CORTEX_MEMORY_DOCS are refused on a push: a pushed source's docs "
                  "roots are those its commit names (cortex-memory.toml), the same for every pusher", file=sys.stderr)
            return 2
        if args.rebuild:
            print("cortex-memory: --rebuild is local; on a server, `--drop-source` a source and push it again",
                  file=sys.stderr)
            return 2
        failed = 0
        for item in items:
            try:
                push_source(client, item.source, ref=settings.ref, echo=echo)
            except ClientError as error:
                echo(f"{item.source.id}: {error}")
                failed += 1
        return 1 if failed else 0
    task = client.request("POST", "/v1/index", {"project": str(root), "sources": [wire(i) for i in items],
                                                "docs": settings.docs, "rebuild": args.rebuild})
    echo(f"indexing {len(items)} sources of {root}")
    task = client.wait(task)
    for row in task["reports"]:
        for line in report_lines(row):
            echo(line)
    if task["state"] != "done":
        print(f"cortex-memory: {task['error']}", file=sys.stderr)
        return 1
    return 0


def _sources(settings, args, layers=(), services=()):
    from .push import narrow, resolve, wire
    _, items = resolve(Path.cwd(), args.sources or settings.sources)
    return [wire(i) for i in narrow(items, layers, services)]


def cmd_search(settings, args) -> int:
    client = connect(settings)
    sources = _sources(settings, args, args.layer, args.service)
    if not sources:
        print("cortex-memory: no source of the project matches that layer or service", file=sys.stderr)
        return 1
    result = client.request("POST", "/v1/search", {"query": args.query, "sources": sources, "limit": args.limit,
                                                   "classes": args.classes}, timeout=600.0)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    for n, hit in enumerate(result["hits"], 1):
        where = " > ".join(hit["heading"]) or "(top)"
        role = hit["role"] + (f" @{hit['alias']}" if hit["alias"] else "")
        sparse = f", sparse #{hit['sparse_rank']}" if hit["sparse_rank"] else ""
        echo(f"{n}. {hit['path']} — {where}  [{role}, {hit['class']}; cosine {hit['dense_score']:.3f}{sparse}]")
        echo(f"   {hit['source']}" + (f" {hit['spec_version']}" if hit["spec_version"] else ""))
        text = " ".join(hit["text"].split())
        echo(f"   {text[:200]}{'…' if len(text) > 200 else ''}")
    if not result["hits"]:
        echo("no hit")
    return 0


def cmd_status(settings, args) -> int:
    client = connect(settings)
    data = client.request("POST", "/v1/status", {"sources": _sources(settings, args)})
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    echo(f"cortex-memory {data['version']} (API {data['api']}), {data['mode']} — model {data['model']} "
         f"({data['model_state']}), sparse {data['sparse']}")
    for c in data["collections"]:
        echo(f"  collection {c['name']}: {c['points']} points{' (current)' if c['current'] else ''}")
    for s in data["sources"]:
        role = s.get("role", "") + (f" @{s['alias']}" if s.get("alias") else "")
        echo(f"  {s['id']} [{role or '—'}] {s['ref'] or 'spec'}: {s['cascade']} cascade, {s['docs']} docs"
             + (f", at {s['commit'][:12]}" if s.get("commit") else ""))
    for warning in data["warnings"]:
        echo(f"  warning: {warning}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
