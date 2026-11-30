# The memory engine

`cortex-memory` searches a project's spec, its team's layers, its services and its docs by meaning:
an agent asks what answers a question, not which file is named like it.
[ADR-016](../adr/ADR-016-memory-engine.md) records the design. [The bench](bench.md) records how
each choice was measured. [Publishing](publishing.md) lists the steps a maintainer takes once.

The engine is a separate, optional component. The `cortex` binary does not change. From 1.12.0
(#431), `cortex mcp` reaches the engine for you. Until then, you run it yourself.

## Install

```bash
uvx --from xodlabs-cortex-memory cortex-memory status      # no install: uv fetches it
pipx install xodlabs-cortex-memory                          # or once, for good
```

It needs Python 3.11 or later. The first command downloads the default model,
`intfloat/multilingual-e5-large` (2.24 GB), into the data folder. Indexing runs on the CPU and
takes about a second per chunk, so a large workspace can take an hour or more the first time.
After that, only what changed is embedded again.

## Commands

| Command | Does |
|---|---|
| `cortex-memory index` | indexes the sources of the project at the working directory, incrementally |
| `cortex-memory index --rebuild` | drops those sources' points first, then indexes them again |
| `cortex-memory index --drop-stale` | removes what no checkout on this machine still reads, and other models' collections |
| `cortex-memory index --drop-source ID` | removes one source's points; on a server, needs the index token |
| `cortex-memory search QUERY [--limit N] [--layer L] [--service ALIAS] [--class C] [--json]` | searches the project's sources; `--layer` is `spec`, `team`, `service`, `developer` or `docs` |
| `cortex-memory status [--json]` | lists collections, the model, and points per source and class |
| `cortex-memory serve [--host H] [--port P]` | runs the service in the foreground, as the image does |
| `cortex-memory mcp` | serves the agent's tools over stdio, for an IDE you configure by hand |
| `cortex-memory bench …` | runs [the bench](bench.md) |

### What a project's sources are

Each source is one repository, identified by its normalised `origin` remote, for example
`github.com/xod-labs/cortex`. The project's sources are:

- the synced spec, `cortex-spec@<version>`;
- the team's folder;
- each service;
- the developer's own files, which are in no repository and stay on this machine.

A service whose folder holds several repositories gives several sources under one role.

**What a source holds:**
- The class `cascade`: the layer folders of each `agents/` folder, plus `project-overview.md` and
  `project-context.md`.
- The class `docs`: its `docs/` folder.
- A team's folder kept as a repository of its own, with `roles/` at its root, counts whole when it
  holds `cortex.team.toml`, or when it commits this line:

  ```toml
  # cortex-memory.toml, at the repository's root
  cascade = ["."]
  ```

  Without either, only files that open with the overlay header count. `index` and `status` list
  the files they skipped and why.
- To name other docs roots, commit them in the same file:

  ```toml
  docs = ["src/content/docs"]
  ```

A documentation repository that is neither a team's folder nor a service joins the project's
sources when `CORTEX_MEMORY_SOURCES`, or `--source`, names its checkout. Its role is `docs`.

## Settings

Each setting has a flag of the same name, except the tokens and keys. A flag would show them in the
process list. A token is read from its variable, or from the file its `_FILE` variable names.

| Variable | Means |
|---|---|
| `CORTEX_MEMORY_HOME` | the data folder; default `~/.cortex/memory`, under `CORTEX_HOME` when that is set |
| `CORTEX_MEMORY_DOCS` | docs roots for a local index, joined by the system's path separator |
| `CORTEX_MEMORY_SOURCES` | checkouts added to the project's sources |
| `CORTEX_MEMORY_URL` | a server: when set, every command is its client, and nothing local starts |
| `CORTEX_MEMORY_TOKEN`, `CORTEX_MEMORY_INDEX_TOKEN` | the server's read token and index token |
| `CORTEX_MEMORY_REF` | on a server, the ref each source is held at; default its remote's default branch |
| `CORTEX_MEMORY_EMBEDDER` | `local` (default) or `openai-compatible` |
| `CORTEX_MEMORY_EMBEDDER_URL`, `…_MODEL`, `…_WINDOW`, `…_KEY_ENV` | the external embedder, its model, its window in tokens, and the variable that holds its key |
| `CORTEX_MEMORY_SPARSE` | hybrid search: `bm25-fr` (default), `bm25-en` or `off` |
| `CORTEX_MEMORY_MODELS` | a folder of models, for a machine with no network |
| `CORTEX_MEMORY_QDRANT_URL`, `CORTEX_MEMORY_QDRANT_KEY_ENV` | a qdrant server behind the service, and the variable that holds its key |

**The hybrid default (`bm25-fr`) is still pending.** It is the best setup the bench measured. The
maintainer decides whether it stays on ([bench](bench.md)).

**An external embedder sends your indexed text to its endpoint**, OpenAI, Mistral or a gateway.
Choose it knowing that.

## The local service

Only one process opens the index: the service. Embedded qdrant admits one process on its folder,
and loading a model takes seconds, which the service pays once.

- **Starting.** Every command except `serve` joins the service through the data folder's
  `service.json`, and starts it when none answers. A lock on `service.lock` makes sure that, of
  several commands started at once, only one starts it and the others join it.
- **Stopping.** The service stops after 30 minutes without a request.
- **Freshness.** Before a search, it re-reads what changed in the checkouts it is asked about, at
  most once every 30 seconds.
- **Access.**
  - It listens on `127.0.0.1` only.
  - Every request carries the bearer token from `service.json`, a file only you can read.
  - A request with a foreign `Host`, or with any `Origin`, is refused. A web page cannot reach it.

To declare the tools in an IDE by hand, have it run `cortex-memory mcp` in the project's folder. The
relay passes calls to the service, so the IDE never holds the index.

## A team's server

The image runs the service for a team:

```bash
docker run -v cortex-memory:/data --env-file memory.env -p 127.0.0.1:6390:6390 ghcr.io/xod-labs/cortex-memory:0.1
```

`memory.env` sets both tokens:
- `CORTEX_MEMORY_TOKEN`, the read token, for developers' IDEs;
- `CORTEX_MEMORY_INDEX_TOKEN`, the index token, for whoever pushes.

Without both, the image refuses to listen beyond the loopback. TLS is a reverse proxy's job. Every
holder of the read token reads every source on the server.

**What a server holds:** committed text only, one ref per source, at one commit.

**What a push sends.** `cortex-memory index`, run with `CORTEX_MEMORY_URL` and the index token:
1. pushes a source only when its checkout is at its ref's commit on the remote, and that commit
   descends from the one the server holds;
2. reads each file from that commit, so neither an uncommitted change nor an ignored file can
   leave the machine;
3. sends only the text the server lacks.

The server takes the push as a task, under a lock per source and collection. A second push answers
`409` at once, and so does a push whose expected commit is no longer the server's.

**Edge cases:**
- **CI** fetches with `fetch-depth: 0`, so that the server's commit is in the checkout's history.
- **After a force-push**, run `cortex-memory index --drop-source <id>`, then push again.
- **A local source** is never pushed: the developer's own files, or a repository without a remote.

With `CORTEX_MEMORY_URL` set, a developer searches the server alone. Their own files are then not
searched. Sending some layers to the server and others to the local service is #431's.

## Versions

`xodlabs-cortex-memory` and `xodlabs-cortex-core` each carry their own semver version, separate from
the Cortex release. The component requires `xodlabs-cortex-core>=0.1,<0.2`.

The image is tagged `<component>-core<core>`, for example `0.1.0-core0.1.0`. The tag `0.1` follows
the newest one.
