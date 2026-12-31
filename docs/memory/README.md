# The memory engine

`cortex-memory` searches a project's spec, its team's layers, its services and its docs by meaning:
an agent asks what answers a question, not which file is named like it.
[ADR-016](../adr/ADR-016-memory-engine.md) records the design. [The bench](bench.md) records how
each choice was measured. [Publishing](publishing.md) lists the steps a maintainer takes once.

The engine is a separate, optional component. The `cortex` binary does not change. From 1.13.0
(#431), `cortex mcp` reaches the engine for you. Until then, you run it yourself.

## Install

```bash
uvx --from xodlabs-cortex-memory cortex-memory status      # no install: uv fetches it
pipx install xodlabs-cortex-memory                          # or once, for good
```

It needs Python 3.11 or later. The first command downloads the default model,
IBM's `ibm-granite/granite-embedding-97m-multilingual-r2` (0.4 GB), into the data folder. Indexing
runs on the CPU, at about six chunks a second on 8 cores: 9,000 chunks take about 25 minutes the
first time. After that, only what changed is embedded again.

## Commands

| Command | Does |
|---|---|
| `cortex-memory index` | indexes the sources of the project at the working directory, incrementally |
| `cortex-memory index --rebuild` | drops those sources' points first, then indexes them again |
| `cortex-memory index --drop-stale` | removes what no checkout on this machine still reads, and the models' collections that no source was read with last; on a qdrant server, only the points of this machine's checkouts that are gone |
| `cortex-memory index --drop-source ID` | removes one source's points; on a server, needs the index token |
| `cortex-memory search QUERY [--limit N] [--layer L] [--service ALIAS] [--class C] [--json]` | searches the project's sources; `--layer` is `spec`, `team`, `service`, `developer` or `docs` |
| `cortex-memory status [--json]` | lists the service, the size on disk, the models in memory and what each takes, the collections, and per source its points per class, its last indexing and how many layer files it skipped |
| `cortex-memory serve [--host H] [--port P]` | runs the service in the foreground, as the image does |
| `cortex-memory stop` | stops the local service, as after a change of `CORTEX_MEMORY_SPARSE`; the next command starts it again |
| `cortex-memory mcp` | serves the agent's tools over stdio, for an IDE you configure by hand |
| `cortex-memory bench …` | runs [the bench](bench.md) |

### What a project's sources are

Each source is one repository, identified by its normalised `origin` remote, for example
`github.com/xod-labs/cortex`. The project's sources are:

- the synced spec, `cortex-spec@<version>`;
- the team's folder;
- each service;
- the developer's own files: those in no repository, and the layer files a repository ignores,
  such as `project-context.md` beside an ignored `agents/`. They stay on this machine. A service in
  no repository is read with them.

A service whose folder holds several repositories gives several sources under one role.

**What is not followed out of the project:** a link that its repository tracks, or a folder that a
committed `cortex.toml` or `cortex.local.toml` names outside it. A clone would otherwise choose what is
read on your machine. A link you made yourself, which git does not track, is followed for `agents/` and
for the spec. The command names what it left out.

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

  Without either, only files that open with the overlay header count. `index` lists the files it
  skipped and why, and `status` says how many.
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
| `CORTEX_MEMORY_DOCS` | docs roots for a local index, joined by the system's path separator; those of a project's last `index` hold until its next |
| `CORTEX_MEMORY_SOURCES` | checkouts added to the project's sources |
| `CORTEX_MEMORY_URL` | a server: when set, every command is its client, and nothing local starts |
| `CORTEX_MEMORY_TOKEN`, `CORTEX_MEMORY_INDEX_TOKEN` | the server's read token and index token |
| `CORTEX_MEMORY_REF` | on a server, the ref each source is held at; default its remote's default branch |
| `CORTEX_MEMORY_EMBEDDER` | `local` (default) or `openai-compatible` |
| `CORTEX_MEMORY_EMBEDDER_MODEL`, `…_WINDOW` | the model, local or external, and its window in tokens |
| `CORTEX_MEMORY_EMBEDDER_URL`, `…_KEY_ENV`, `…_KEY_FILE` | the external embedder's endpoint, and the variable that holds its key, or the file |
| `CORTEX_MEMORY_EMBEDDER_QUERY_PREFIX`, `…_DOCUMENT_PREFIX` | what the external embedder's model reads before a question, and before a document; default none |
| `CORTEX_MEMORY_EMBEDDER_TIMEOUT` | the seconds an external embedder has to answer a request; default 60 |
| `CORTEX_MEMORY_SOURCE_MODELS` | on a server, the file that gives a source its model ([below](#a-teams-server)) |
| `CORTEX_MEMORY_SPARSE` | hybrid search: `bm25-fr` (default), `bm25-en` or `off` |
| `CORTEX_MEMORY_MODELS` | a folder of models, for a machine with no network |
| `CORTEX_MEMORY_QDRANT_URL`, `CORTEX_MEMORY_QDRANT_KEY_ENV` | a qdrant server behind the service, and the variable that holds its key |

**Hybrid search is on, and the default model needs it.** Alone, granite does not pass the bench's
gate; with BM25 it does ([bench](bench.md)). Keep `off` for another model.

### Choosing a model

The local models, each with its maker:

| `CORTEX_MEMORY_EMBEDDER_MODEL` | Maker | Size | Choose it for |
|---|---|---|---|
| `ibm-granite/granite-embedding-97m-multilingual-r2` | IBM | 0.4 GB | the default: fast, small |
| `hotchpotch/bekko-embedding-v1-a8m` | hotchpotch, an individual | 0.2 GB | speed: about three and a half times faster to index, with recall the bench cannot tell from granite's |
| `MongoDB/voyage-4-nano` | MongoDB (Voyage AI) | 1.4 GB | questions in one language on text in another; about four times slower to index, and 6 GB of memory. Its ONNX files are a community conversion |
| `intfloat/multilingual-e5-large` | Microsoft | 2.2 GB | the first bench's choice; four to eight times slower to index |
| `sentence-transformers/paraphrase-multilingual-mpnet-base-v2`, `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | Sentence Transformers | 1.0 and 0.2 GB | comparison only |
| `minishlab/potion-multilingual-128M` | Minish Lab | 0.5 GB | a first index in seconds, with lower recall |

The first three are pinned to one commit of their repository.

**To change model**, name it, then index:

```bash
export CORTEX_MEMORY_EMBEDDER_MODEL=hotchpotch/bekko-embedding-v1-a8m
cortex-memory index
```

- **Set the variable where every command of the project reads it**, your IDE included. A command, or an
  IDE's relay, that does not see it names the default local model: the project is then read with that one,
  and until it is, only a previous local model answers. Where a program sees no variable, give the settings as
  flags, before the command: `cortex-memory --embedder-model <model> mcp`. `CORTEX_MEMORY_EMBEDDER_KEY_FILE`, or
  `--embedder-key-file`, names the key's file; a relay reads it at each call.
- **Each project may have its own model.** Every command names its model to the service, which holds
  several side by side. A source that two projects read with two models, often the spec, is embedded once
  for each.
- **A model costs memory while it is used**, 1 to 6 GB, in a process of its own. It loads at the first
  call that names it, and leaves after 10 minutes without one. Cortex sets no limit: `status` says what
  each takes.
- **`CORTEX_MEMORY_SPARSE` and `CORTEX_MEMORY_QDRANT_URL` are the service's**, the same for every model.
  A command whose own differ says so: run `cortex-memory stop`, then the command again.
- **The previous model answers meanwhile.** Each source moves to the new model once it is whole there.
  Until then, the local model that last read it whole answers for it, with the text it held then: an edit
  made since is found once the source has moved. Each hit names its `model`, `status` the one that answers
  for each source. Both models are in memory for that time.
- **An external model never answers in place of another.** Coming from one, a source answers nothing until
  the new model holds it.
- **Going back is quick.** Each model, at each window, has its own collection, and the previous one is
  kept: `cortex-memory index` then embeds only what changed since. Once your choice is made,
  `cortex-memory index --drop-stale` removes the collections that read no source last. Another project's
  stays, as long as one of its sources was read last with its model: when two projects share all their
  sources, the one searched last keeps its collection, and the other's is made again at its next search.
  On a qdrant server, which other machines may use, drop the collection yourself.

### An external embedder

**It sends your indexed text to its endpoint**, OpenAI, Mistral or a gateway. Choose it knowing
that. Any endpoint that speaks `POST /v1/embeddings` serves, a local Ollama or vLLM too.

- **Prefixes.** The protocol does not say which text is a question and which a document. Some models
  need to know, by a prefix their card gives: for e5, `query: ` and `passage: `, the final space
  included. Set both; without them, such a model finds less.
- **Its key** is read by the command, from the variable that `…_KEY_ENV` names or from the file that
  `…_KEY_FILE` names, and goes to the local service with each call. The service keeps it in memory: it is
  in no file, no log and no answer.
- **A slow endpoint.** Requests start at 8 texts, grow up to 64 while the endpoint answers fast, and
  shrink when it slows down or refuses their size. Raise the timeout only when a single text takes
  longer than it. A busy endpoint (429, 502, 503, 504) is asked again, four times in all.
- **Long texts.** The engine has no tokenizer for an external model: it estimates, and keeps a
  quarter of the window spare. A text the endpoint still refuses is cut and sent again, and the
  service's log says so.

## The local service

Only one process opens the index: the service. Embedded qdrant admits one process on its folder,
and loading a model takes seconds, which the service pays once. Each model has its own folder in
`index/`, opened with it and closed once unused.

- **Starting.** Every command except `serve` joins the service through the data folder's
  `service.json`, and starts it when none answers. A lock on `service.lock` makes sure that, of
  several commands started at once, only one starts it and the others join it.
- **Stopping.** The service stops after 30 minutes without a request, or on `cortex-memory stop`. An
  IDE's relay starts it again at its next call.
- **Freshness.** Before a search, it re-reads what changed in the checkouts it is asked about, at
  most once every 30 seconds. An edit of a few sections is found by the search that follows it.
- **Updating.** After an update that changes the service's API, as from 1.11 to 1.12, the next command stops
  the older service and starts its own ([below](#updating-from-111)). After another, the one that runs goes
  on until it stops: `cortex-memory stop` makes the next command start the new one.
- **Access.**
  - It listens on `127.0.0.1` only.
  - Every request carries the bearer token from `service.json`, a file only you can read.
  - A request with a foreign `Host`, or with any `Origin`, is refused. A web page cannot reach it.

### While an index runs

A search waits 5 seconds at most for what it re-reads, then answers. The index goes on in the
background, and the service does not stop before it ends.

- **A source read for the first time answers nothing until it is read whole.** The others answer
  meanwhile: often the spec, which another project had indexed.
- **A source already read whole keeps answering** as it was, until each changed section is written.
- **The answer says what is missing.** `--json` and the agent's tool give `indexing` beside `hits`: one row
  for each source being read, with whether it `answers`, the chunks `done` and their `total`, the
  `seconds_left` at the pace so far, and the `error` of its last read when that one failed. It is empty
  when every source was read. `search` and `status` print the same rows as `being read: …`. In a search, a
  source that is not being read and does not answer has a row too, with no `done` and the reason as its
  `error`: its model is loading or failed to load, or it was not pushed since a change of model.
- **Small first.** Sources take turns, about two seconds each: a re-read passes before a first read, and
  a small source before a large one. A team's rules are ready before its documentation.
- **An index cut short** — a service stopped, a machine turned off — takes up where it was at the next
  search or `index`. No text already written is embedded again.
- **A drop waits.** `--drop-stale` and `--drop-source` wait 10 seconds for the sources being read, then
  give up and drop nothing.
- **A model still loading** is waited for 30 seconds. Past that, a search that no other model can answer
  fails and names the model: the first download takes minutes. A local `cortex-memory index` waits as long
  as it takes; a push fails too, and is to be run again.
- **A model that failed to load** says why, and is tried again at the next call. The previous model does not
  answer in its place: that would hide it.

To declare the tools in an IDE by hand, have it run `cortex-memory mcp` in the project's folder. The
relay passes calls to the service, so the IDE never holds the index.

## A team's server

The image runs the service for a team:

```bash
docker run -v cortex-memory:/data --env-file memory.env -p 127.0.0.1:6390:6390 ghcr.io/xod-labs/cortex-memory:0.2
```

`memory.env` sets both tokens:
- `CORTEX_MEMORY_TOKEN`, the read token, for developers' IDEs;
- `CORTEX_MEMORY_INDEX_TOKEN`, the index token, for whoever pushes.

Without both, the image refuses to listen beyond the loopback. TLS is a reverse proxy's job. Raise
the proxy's limit on a request's body (nginx's is 1 MB): a source's first push sends its whole text
in one request. Every holder of the read token reads every source on the server.

**What a server holds:** committed text only, one ref per source, at one commit.

**What a push sends.** `cortex-memory index`, run with `CORTEX_MEMORY_URL` and the index token:
1. pushes a source only when its checkout is at its ref's commit on the remote, and that commit
   descends from the one the server holds;
2. reads each file from that commit, so neither an uncommitted change nor an ignored file can
   leave the machine;
3. sends only the text the server lacks.

The server takes the push as a task, under a lock per source and collection. A second push answers
`409` at once, and so does a push whose expected commit is no longer the server's. A source pushed for the
first time answers once the push ends; until then a search lists it in `indexing`.

**A model of its own for some sources.** The server's settings name the model of every source. To give
some another, set `CORTEX_MEMORY_SOURCE_MODELS` to a file like this one, and restart the server:

```toml
[[model]]
sources = ["github.com/example/handbook"]
model = "MongoDB/voyage-4-nano"

[[model]]
sources = ["github.com/example/api", "github.com/example/app"]
embedder = "openai-compatible"
url = "https://embeddings.example.com/v1"
model = "their-model"
window = 8192
key_env = "EMBEDDINGS_KEY"     # or key_file; the key itself is refused here
```

`query_prefix`, `document_prefix` and `timeout` are as in the settings. A search over sources of several
models merges their lists by rank. A client names no model to a server: such a call is refused.

**Edge cases:**
- **CI** fetches with `fetch-depth: 0`, so that the server's commit is in the checkout's history.
- **After a force-push**, run `cortex-memory index --drop-source <id>`, then push again.
- **A local source** is never pushed: the developer's own files, or a repository without a remote.
- **After a change of the server's model**, each source moves at its next push. The previous local model
  answers for it until then, and `status` names the sources not pushed again. When the new model does not
  load, its sources stop answering and say why; those of other models go on.

With `CORTEX_MEMORY_URL` set, a developer searches the server alone. Their own files are then not
searched. Sending some layers to the server and others to the local service is #431's.

## Updating from 1.11

1. **Update a server first or last, as you like**: each version's commands search and push to the other's.
2. **Restart your IDEs** once `cortex-memory` is updated. A relay left open on 1.11 names no model: it gets
   the service's, and is refused when that one is external.
3. **The first start moves the embedded index**, each model in a folder of its own: nothing is embedded again, and it
   takes about a minute for 9,000 chunks. A search that waits 30 seconds for it says so. The old folder goes
   once every copy is in place, so the disk holds both for that time.
4. **`--drop-stale` keeps every collection** whose sources were not read again since the update.

**To go back to 1.11**, close your IDEs first, since a relay left open on 1.12 would start 1.12 again. Then run
`cortex-memory stop`, and install `xodlabs-cortex-memory==0.1.2`. On a qdrant server, it finds its collections as they
were. Embedded, it finds no index:
- on your machine, it reads the sources again at the next `cortex-memory index`;
- on a server, its record still says that each source is up to date: run
  `cortex-memory index --drop-source <id>` for each, then push again.

Updated once more, a server takes each source that was pushed meanwhile, as 1.11 served it, whatever the model
it has in 1.12. If 1.11's model was an external one that 1.12 does not use, a source pushed at a new commit does
not answer until it is pushed again. Your machine reads its own again. If hybrid search was turned on or off
meanwhile, some of a server's sources are to be pushed again: `status` names them. When nothing was pushed to
1.11 meanwhile, `status` names none, and the index refuses each push until the setting is put back
([#484](https://github.com/xod-labs/cortex/issues/484)).

A source that 1.11 itself was given with two models, one after the other, keeps the text of each. If 1.12 reads it with
the first, it answers with that older text until the next push
([#486](https://github.com/xod-labs/cortex/issues/486)).

## Versions

`xodlabs-cortex-memory` and `xodlabs-cortex-core` each carry their own semver version, separate from
the Cortex release. The component requires `xodlabs-cortex-core>=0.2,<0.3`.

The image is tagged `<component>-core<core>`, for example `0.2.0-core0.2.0`. The tag `0.2` is
the highest version of its line: name the whole tag to stay on one.
