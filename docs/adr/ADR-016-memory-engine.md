# ADR-016 — The memory engine: a `VectorStore`, an `Embedder`, and the component that runs them

- **Status:** Implemented
- **Date:** 2026-11-29 (proposed and accepted after three reviews, with the arbitrations of 2026-11-29 recorded in #38, §2, and the amendments listed in §9) · 2026-12-28 (implemented, 1.11.0)
- **Authors:** Cortex maintainers (initiated by the maintainer, drafted by @Oolon)
- **Affects:** `core/cortex_core/` (the two interfaces), a new `memory/` directory (the `xodlabs-cortex-memory` distribution, the `cortex-memory` command, its image), `.github/workflows/memory-publish.yml` (new), `.github/workflows/release.yml`, `.github/workflows/pypi.yml`, `.github/actions/release-gate/`, `docs/`
- **Relates to:** [ADR-003](ADR-003-persistence-state-layer.md) §2 (the firewall: what lives in git, what lives in a store) · [ADR-007](ADR-007-cortex-core.md) §3.3 (the core, standard library only) and §9 (its distribution's name) · [ADR-008](ADR-008-cortex-binary.md) (the binary, which this record does not change) · [ADR-009](ADR-009-release-cycle.md) §3.2 (the release gate), §3.4 (the draft a maintainer publishes) and §3.5 (the guard) · [#38](https://github.com/xod-labs/cortex/issues/38) · [#431](https://github.com/xod-labs/cortex/issues/431) (the entry, next record)

## Size

| Criterion | Score | Why |
|---|---|---|
| Phases | M (2) | four phases: the bench, the interfaces, qdrant and the embedders, the component |
| Public surface | L (3) | the `cortex-memory` command and its six subcommands, its environment variables, the service's MCP tools and indexing API, the image, two distributions on PyPI |
| User files Cortex writes | S (1) | none: the engine writes only its own data folder |
| Environment matrix | M (2) | the three systems, embedded or server, the image — and, since the first review, both workspace flavours (below) |
| Existing ADRs touched | M (2) | ADR-003; ADR-007, whose distribution gets a real version; ADR-009, whose release gate checks the distributions' versions, and whose published release triggers a publication to PyPI and to a registry |

**10 — M.** Budget: 3 review passes, 2 counter-review rounds each, 60 commits. It is the only record of 1.11.0: the release's size is the record's. The first review brought in both workspace flavours — a root in git, or a root in none whose team folder and services are repositories of their own (ADR-006): the matrix would now score L, and the total 11, still M. The size does not move once the first review started ([§10.1](../process/adr-implementation.md#101-the-size)); the difference is recorded at closing (§10.5).

Budget: the text took 58 of the 60 commits through three reviews. On 2026-11-29, after the third, the contributor who carries the record raised the release's commit budget to 100 — L's — for its phases (§10.3); the review budget stays M's.

Split: done before this text. #38 whole — the engine, `cortex mcp`, the `memory.*` keys, the registration in each tool, `cortex search` — scored **15 — L**. The contributor who carries it split it on 2026-11-29 into two records, as #98 was: this one, the engine, and the entry, #431 (1.12.0). The cut follows the code: the binary refuses a key it does not know, so whatever reaches the configuration cascade changes the binary, ADR-013 and the tools' files; the engine changes none of them.

---

## 1. Context

An agent of Cortex knows what the cascade puts in front of it: the bootstrap, the role, the capabilities that the project's context names, and the files it opens. It finds the rest by name. The runtime matches a capability by its file's stem (`runtime/cortex_runtime/context.py`): `databases/postgresql.md` answers "postgresql", never "Postgres". An assistant in an IDE greps, or reads what the bootstrap points at. Neither finds a passage by what it means, and neither can tell which of a hundred ADR sections answers a question.

Wave 1 gives agents a memory: what they learn while working outlives the conversation, at three levels — the developer's, the team's, the spec's (#39, #430). A memory is recalled by meaning, so wave 1 needs, first, a way to store and query vectors. That is this record. It is the foundation the next three stand on, and it is useful alone: searching the spec, the team's layers and the docs by meaning.

Three constraints frame it:

- **The `cortex` binary stays standard library only** (ADR-008). A vector database and an embedding model are hundreds of megabytes of native code; they cannot ride inside an 8 MB binary.
- **Git defines the agent; a store holds what an agent produces** (ADR-003 §2). A vector index is derived data: it is never where a fact lives.
- **Measured, not assumed.** *MeMo: Memory as a Model* (arXiv 2605.15156) measures every retrieval setup between two bounds — no context at all, and perfect retrieval. A retrieval that does not beat the first bound costs tokens for nothing; the distance to the second is what tuning can still win.

## 2. Decision

The arbitrations of 2026-11-29, recorded in #38, by the contributor who carries the change:

1. **Two orthogonal, swappable interfaces**, `VectorStore` and `Embedder`, in `cortex_core`, standard library only. They stay at the common denominator of vector stores — upsert, search, delete, a basic filter — so pgvector or Chroma can slot in. What only some backends do sits behind a capability flag.
2. **qdrant is the first backend**, embedded (a folder, in process) or a server.
3. **The embedder is local by default** — multilingual, since the team writes in several languages, run on the CPU, nothing leaving the machine. **An external one is optional**, in configuration.
4. **Search is hybrid**: a dense vector and a sparse, BM25-like one, fused — where the bench shows it beats dense alone.
5. **A separate, optional component** carries the backends, the embedders and the service: the Python distribution `xodlabs-cortex-memory`, run with `uvx` or `pipx`, and a Docker image, which is also the team server. The main binary does not change in 1.11.0.
6. **The index is never the truth.** Files are the truth of what is indexed in 1.11.0; the SQL store of #39 will be that of memories. An index can always be dropped and rebuilt from them. One collection per embedding model.
7. **An evaluation bench comes first**, before any backend: a gold set drawn from this repository, recall@k, and both bounds.
8. **Sharing never goes through git**, and the entry — how an IDE reaches the engine, and the keys of the cascade that choose local or server — is #431's. Until then the engine is configured by its own flags and environment.

Three more, arbitrated on 2026-11-29 in the first review:

9. **The server ships in 1.11.0**, before the collective decision (#430): it holds committed text only (§3.4), so nothing private can reach it before #39 and #430 say who sees what.
10. **Each distribution has a version of its own**, by semver, moved when it changes — not the Cortex release's (§3.10).
11. **The interfaces stay in `cortex_core`**: the runtime, which depends on the core already, can use them without the component's weight; and the component needs the core anyway, to resolve the cascade.

Two more, arbitrated on 2026-11-29 in the second review:

12. **A documentation repository is a source when it is named** — one that is neither a team's folder nor a service, such as a product's guide: its own commit names its docs roots, a project adds it to its sources by name, and its CI, or any pusher, pushes it to a server like any source (§3.4).
13. **A server or the local service, never both**: with `CORTEX_MEMORY_URL` set, every command is the server's client (§3.8). Sending each layer to one or the other is #431's, whose keys already let the team win.

## 3. Detailed contract

### 3.1 The two interfaces — `cortex_core.vectors`

A module of the core, standard library only like the rest of it (ADR-007 §3.3): `typing.Protocol`s and frozen `dataclass`es, no implementation but the reference one (§3.2).

```python
@dataclass(frozen=True)
class SparseVector:
    indices: tuple[int, ...]
    values: tuple[float, ...]

@dataclass(frozen=True)
class Point:
    id: str                      # a UUID, deterministic (§3.4)
    dense: tuple[float, ...]
    sparse: SparseVector | None
    payload: Mapping[str, Any]   # JSON values only

@dataclass(frozen=True)
class Query:
    dense: tuple[float, ...]
    sparse: SparseVector | None = None

@dataclass(frozen=True)
class Match:                     # field == value, or field in values
    field: str
    value: str | int | bool | None = None
    any_of: tuple[str | int | bool, ...] = ()

@dataclass(frozen=True)
class Filter:                    # every match holds
    must: tuple[Match, ...]

@dataclass(frozen=True)
class CollectionInfo:
    name: str
    model_id: str
    dimension: int
    sparse: bool
    points: int

@dataclass(frozen=True)
class Hit:
    id: str
    score: float                 # higher is closer; fused when the query is hybrid
    dense_score: float           # the cosine similarity to the query, on every hit
    sparse_rank: int | None      # the hit's rank in the sparse list, from 1; None when it is not in it, or the query is dense
    sparse_score: float | None   # the hit's score in that list, as the store ranked it; None with sparse_rank
    payload: Mapping[str, Any]   # the chunk's text is its "text" field (§3.4)

class Embedder(Protocol):
    model_id: str                # stable and versioned: "fastembed:<model>", "openai-compatible:<host>/<model>"
    dimension: int
    window: int                  # the tokens a chunk may hold: at most where the model truncates, chosen by the bench
    def count(self, text: str) -> int: ...                           # tokens, as the model counts them, special tokens left out
    def split(self, text: str, *, budget: int, overlap: int) -> list[str]: ...   # pieces of at most `budget` tokens
    def embed_documents(self, texts: Sequence[str]) -> list[tuple[float, ...]]: ...
    def embed_query(self, text: str) -> tuple[float, ...]: ...

class SparseEncoder(Protocol):
    model_id: str
    def encode_documents(self, texts: Sequence[str]) -> list[SparseVector]: ...
    def encode_query(self, text: str) -> SparseVector: ...

class VectorStore(Protocol):
    capabilities: frozenset[str]   # "hybrid", "payload_index", "server" …
    def ensure_collection(self, name: str, *, model_id: str, dimension: int, sparse: bool) -> None: ...
    def upsert(self, collection: str, points: Sequence[Point]) -> None: ...
    def search(self, collection: str, query: Query, *, limit: int, where: Filter | None = None) -> list[Hit]: ...
    def delete(self, collection: str, *, ids: Sequence[str] = (), where: Filter | None = None) -> int: ...
    def count(self, collection: str, where: Filter | None = None) -> int: ...
    def collections(self) -> list[CollectionInfo]: ...
    def drop_collection(self, name: str) -> None: ...
```

- **An `Embedder` splits by its own tokens.** `count` and `split` use the model's tokenizer; an embedder without one — an external endpoint — counts four characters a token, against the window its configuration gives.
- **Documents and queries embed apart.** Multilingual models of the e5 family want a prefix that differs (`query:`, `passage:`); an `Embedder` hides it.
- **A `Match`** sets `value` or `any_of`, exactly one: `value` is `None` when `any_of` is used, and never means null.
- **A `Filter`** is the common denominator: equality on a keyword field, membership in a list (`any_of`), and their conjunction. Nothing else — no range, no full text, no negation, no null in 1.11.0: a field that may be empty holds `""`, which a filter matches like any value. Each backend translates it; pgvector would to a `WHERE`, Chroma to its `where`.
- **A `Query`** holds a dense vector, and a sparse one when the store has `hybrid`. A store without it searches the dense one and says so in each hit (`score == dense_score`).
- **Each hit keeps its score in each list.** A hybrid search runs the dense list and the sparse one, and fuses them itself by reciprocal rank — `k` = 60, each list searched `4 × limit` deep and at least 50, values the contract suite pins —, so that the scores of both survive the fusion. `dense_score` is on every hit: a hit found by the sparse list alone has its cosine computed from its stored vector. `sparse_score` is the score the sparse list gave, never one recomputed: qdrant applies the IDF modifier at query time, from the collection's statistics, so a stored sparse vector alone cannot give it. The contract suite checks `dense_score` against a cosine computed apart, and `sparse_score` against the score of a sparse search alone.
- **`ensure_collection` refuses a collection that exists with another `model_id` or dimension.** Vectors of two models are never compared (§3.4).
- Errors are one exception, `VectorStoreError`, whose message names what failed and what to do.

The `Embedder` is a provider abstraction. The multi-provider record (#40) will absorb it: it is written knowing that, with nothing a provider mechanism would have to undo.

### 3.2 The reference backend and the contract suite

- **`cortex_core.vectors.InMemoryVectorStore`**, pure Python, brute-force cosine, `hybrid` included (reciprocal-rank fusion done in Python). It is the specification in code: every behaviour the contract states, it has. Tests use it, and so does the bench's harness.
- **A contract suite**, in `memory/tests/contract/`, parametrized over every backend: idempotent upsert, ordering and ties, each filter form, deletion by id and by filter, a model mismatch refused, Unicode payloads, an empty collection, the capability flags telling the truth (a store that claims `hybrid` fuses). For each embedder with a tokenizer, every text as embedded — prefix and heading path included — holds in its `window`. A new backend is accepted when it passes the suite, nothing else.
- A **deterministic test embedder** — hashed character n-grams to a fixed dimension — lets the suite and CI run without downloading a model. It is never offered to users.

### 3.3 Where things live

| What | Where | Why |
|---|---|---|
| The spec, the team's layers, the docs | git | ADR-002, ADR-003: they define the agent |
| The vector index | the data folder's `index/`, or the team server | derived, rebuildable, operational (ADR-003) |
| The models | the data folder's `models/`, or baked in the image | downloaded once, never in a project |
| The service's address and token | the data folder's `service.json`, mode 0600 | per machine, never committed |
| The checkouts indexed | the data folder's `checkouts.json` | what `--drop-stale` compares with the disk |

`index/` is reserved to the stores: a backend keeps its files in a folder of its name there, and nothing else writes in it. The data folder is `CORTEX_MEMORY_HOME`, by default `memory/` in Cortex's store (`~/.cortex/memory`, under `CORTEX_HOME` when set). `cortex prune` does not touch it.

### 3.4 What 1.11.0 indexes, and how

1.11.0 indexes **documents**: the sources a project's resolution reads — the spec, the team's folder, each service, the developer's own files — found through `cortex_core` (ADR-007), each indexed whole. Memories come with #39.

- **A source** is where a file comes from, and what identifies it:
  - a file of a synced spec — a release in Cortex's store, `~/.cortex/versions/<version>`, whose archive its checksum fixed (ADR-008 §3.3) — is in the source `cortex-spec@<version>`, the same on every machine. A spec read from a checkout (`reads = ""`), Cortex's own repository among them, is not one: its files are its repository's, like any other;
  - any other file is in the nearest git repository holding it, identified by its `origin` remote — as `git remote get-url origin` gives it, `insteadOf` rewrites applied — normalised to `host/path`: `github.com/xod-labs/cortex`. The normalisation drops the scheme (`https://`, `http://`, `ssh://`, `git://`), the credentials (`user@`, `user:token@`), the port, a trailing `/` and a final `.git`; it reads the scp-like form, `git@github.com:xod-labs/cortex.git`, as `ssh://` with the path after the colon; it lowercases the host, never the path. So `git@github.com:xod-labs/cortex.git`, `https://user:token@GitHub.com/xod-labs/cortex/` and `ssh://git@github.com:22/xod-labs/cortex` are one source. A remote that names a local path or `file://` is no remote: the source is local. Known limits, in the test matrix too: a path's case is kept, so `Xod-Labs/cortex` and `xod-labs/cortex` — one repository on GitHub — are two sources, as the team writes its remotes; a host whose SSH and HTTPS paths differ, Azure DevOps' among them, gives two; two servers on one host, on two ports, give one. A project root, a team's folder, a service: each can be a repository of its own, and each is then a source of its own. A workspace root in no repository whose team folder and services are repositories — flavour 2.B of ADR-006 — is the common case;
  - a file in no repository, or in one without a remote, is in a local source, identified by its absolute path: indexed on this machine, never pushed.

  None needs a registry entry: ADR-011's names are per machine.
- **What a source holds does not depend on who reads it**: the markdown files of its cascade roots' layer folders — `roles/`, `capabilities/`, `workflows/`, `personalities/` — and its `project-overview.md` and `project-context.md` files, at any depth — class `cascade` —, and the markdown files of its docs roots — class `docs`. Its **cascade roots** are read from the commit, never from a project's view: every `agents/` folder of the repository, at any depth — a team's folder, a service's overlays —; the folder that a `cortex.toml` committed at the repository's root names in its stead (ADR-013 §3.6); and the repository's root itself when it is a team's folder kept as a repository of its own, as in a 2.B workspace (ADR-006), whose `roles/` and `capabilities/` are at its root. An `agents/` folder, and a spec source's, count whole: base files, overlays and custom additions alike. The test is for a repository's root alone: it is a team's folder, and counts whole, when it holds the team's file, `cortex.team.toml` (ADR-013), or when its committed `cortex-memory.toml` says so — `cascade = ["."]`, a line the team commits once, since a team's folder may have no team's file. Without either, only the files of its layer folders that open with the overlay header, `<!-- OVERLAY` ([extending-layers](../extending-layers.md)), count — so that a service's Ansible `roles/` or its CI's `workflows/` are never read as the cascade —, and the others are skipped, never silently: `index` and `status` count the layer files each source skipped, and say why and which line to commit. Which source is the project's spec, its team's folder, one of its services or the developer's is the project's view, not the source's: the caller resolves it, and turns a layer or a service into the sources to search (§3.8). A service whose folder holds several repositories is several sources under one role; a service's `project-overview.md` or `project-context.md` that is not committed is in a local source, searched on its machine and never pushed; a repository beside the services — a team's tools, its docs — enters through `CORTEX_MEMORY_SOURCES`, a key with #431. None of them needs a rule of its own. Two workspaces that read one repository read the same sections, and two pushers of one commit send the same list.
- **The docs roots** of a source are its own, read from its commit: the folders that a `cortex-memory.toml` committed at its root names — `docs = ["src/content/docs"]`, relative paths inside the repository, a file the team writes, never Cortex —, or its `docs/` folder when it has no such file. A path that is absolute, holds `..` or leaves the repository is refused. A file is in one class: a file both a cascade root and a docs root select is `cascade`. Every reader and every pusher reads the same roots. Locally, `CORTEX_MEMORY_DOCS` (or `--docs`, several joined by the system's path separator) replaces them for a local index alone. #431 turns both into keys. Markdown is `.md` and `.mdx`, read alike.
- **A documentation repository** — neither a team's folder nor a service, such as a product's guide — is a source like any other, its docs roots named by its own `cortex-memory.toml`. A project adds it to its sources by naming its checkout in `CORTEX_MEMORY_SOURCES` (or `--source`), which adds to the sources the project resolves, never replaces them. `cortex-memory mcp` names it with the project's sources, locally as on a server; on a server, it is found once it was pushed (below).

- **A client sends sections; the service chunks them.** A client splits a markdown file at its headings and sends each section with its heading path and its hash. The service, which alone knows the model that embeds — locally as on a server — splits each section with that embedder's `split`, so that each chunk — with the heading path in front of it, so that it reads alone, and the model's own prefix, e5's `passage: ` — holds in the model's window: the budget is the window less the tokens of both, and less the special tokens the tokenizer adds — `[CLS]` and `[SEP]`, or `<s>` and `</s>` —, which `count` leaves out — a contract the suite checks, since tokenizers add them by default. A heading path longer than half the budget is cut to it, and the overlap is an eighth of the budget, never of the window. An embedder with no tokenizer counts four characters a token and keeps a quarter of its window spare. fastembed 0.9.1 truncates every one of its multilingual models at 512 tokens; the two `paraphrase-multilingual` models were trained on 128. Their window is therefore a variable of the bench, measured at 128 and at 512; `multilingual-e5-large` has 512, and `potion-multilingual-128M`, a static model with no limit, is given 512. The window costs points: a team's workspace measured in review held 27,460 chunks at 128 tokens and 8,700 at 512, one of its documentation folders 21,326 at 128. The bench records the chunks per section and the points per corpus of each setup.
- **The payload** of each chunk: `kind` (`document`), `source`, `ref` (on a server, the branch indexed; locally, `local:` and the checkout's absolute path, so that two checkouts of one remote — two worktrees, two workspaces — never share a point), `class` (`cascade` or `docs`), `path` (relative to its source), `heading`, `occurrence` (below), `chunk` (the chunk's index in its section), `text` (the chunk's), `spec_version` (a spec source's version, `""` for any other), `hash` (SHA-256 of the section's text), `indexed_at`. `kind`, `source`, `ref` and `class` are indexed fields where the store has `payload_index`; `source` is the tenant field on a server.
- **A point's id** is a UUID v5 of `source`, `ref`, `path`, heading path, `occurrence` — the occurrence of that heading path in the file, from 0, so that two sections of one title differ — and `chunk`: the same section keeps its ids across runs, and on a server across clones.
- **Indexing is incremental.** A section whose `hash` did not change is neither sent nor embedded again; the points of a section or a file that is gone — from the working tree locally, from the pushed commit on a server — are deleted, and so are those of a file the current roots no longer select, still on disk or not. A full rebuild is `cortex-memory index --rebuild`.
- **A collection** is named `cortex_documents__<model slug>`, records its `model_id` and dimension, and holds one model's vectors. Changing the model creates a new collection, which the service fills by chunking again the sections it is sent: locally from the files, on a server from the next push of each source; the old one is listed by `cortex-memory status` and dropped by `cortex-memory index --drop-stale`.

#### Pushing to a server

A server holds committed text only: a developer's own files — in no repository, or ignored by theirs — are never sent, and their `project-overview.md` and `project-context.md` stay on their machine, as memories stay private until #39 and #430 say otherwise.

- **What leaves the machine.** Each file is read from the commit pushed (`git show <commit>:<path>`), never from the working tree: neither an uncommitted change nor an ignored file can leave. A local source is never pushed.
- **One ref, one commit.** The server holds one ref per source — `CORTEX_MEMORY_REF`, by default its remote's default branch — at one commit, which it records for each collection — after a model change, the new collection holds none until a push fills it. `index` pushes a source only when its checkout's `HEAD` is that ref's commit on the remote, fetched just before, and is the commit the collection holds or descends from it — the same commit refills a new collection; a source that is not is skipped, with a line saying why. A pusher needs the history back to the server's commit: CI fetches with `fetch-depth: 0`.
- **What a push sends.** The client reads the server's list of the source's sections in the collection the push goes to — their keys and hashes, that source's and that collection's alone — and sends the commit, the server's commit it checked against, the source's full list of sections as keys and hashes, and the text of those whose hash the server's list lacked: what did not change is never sent again.
- **Compare and swap.** The server applies a push atomically, only if the commit it records for that source and collection is still the one the client checked against and every hash of the list is one that source holds in that collection, or is sent — otherwise it answers `409`, and the client reads its list again and retries: of two pushes racing from one commit, the second finds the first's. It then embeds what is new, deletes what the list lacks, and records the commit. A push of an older commit is refused, so the newest always wins, whoever pushes it.
- **A push is a task.** Embedding thousands of sections on a server's CPU takes minutes, longer than a reverse proxy waits. The server checks the push, takes a lock on its source and collection, and answers `202` with a task id at once; `index` follows the task through `status` until it ends, and prints its progress. A second push to a source and collection whose lock is held is answered `409` at once. The commit is recorded when the task ends, and only then: a task that fails — a crash, a restart — leaves the previous commit recorded and the lock released, and the push is run again. Ids being deterministic (above), a push run again upserts the same points: it never duplicates one. "Atomic" is the record's compare-and-swap, not read isolation: while a task runs, a search may see that source's old sections and new ones side by side.
- **A force-push.** A ref rewritten by a force-push makes every push refused, its commit no longer descending from the server's, until `index --drop-source` drops the source; the next push fills it again.
- **The docs roots** of a pushed source are those its commit names (above), the same for every pusher: `--docs` and `CORTEX_MEMORY_DOCS` are refused on a push. A source that `CORTEX_MEMORY_SOURCES` adds is pushed under the same rules as the project's own — its CI, or any pusher at its ref's commit, pushes the same list.
- **The spec.** A spec source has no commit: its `ref` is `""`, and it is read from Cortex's store, which `cortex sync` filled from a checked archive (ADR-008 §3.3) — the one exception to reading from a commit. A push sends it whenever the collection it goes to lacks it — at first, after a model change, after a `--drop-source` — and never otherwise: its text is the same on every machine.
- **Removing.** `index --drop-source <id>`, with the index token, removes a source from a server. Locally, `--drop-stale` also removes the points of a checkout whose folder is gone, and the spec sources no checkout indexed on this machine still reads.

### 3.5 qdrant

The backend wraps `qdrant-client`, in three modes:

| Mode | Opened with | For |
|---|---|---|
| embedded | `path=<data folder>/index/qdrant` | one developer's machine, no server |
| server | `url=`, and an API key from the environment | the team server, the image (§3.8) |
| in memory | `:memory:` | tests |

- **Embedded mode holds a lock on its folder**: one process at a time. Only the service opens it (§3.8); every other command is its client. #431 builds on that to let several IDEs share one service.
- **Hybrid** is two named vectors per point, `dense` (cosine) and `sparse` (with qdrant's IDF modifier, applied at query time). The backend sends both searches in one batch call, filters included, and fuses their lists by reciprocal rank as the reference store does (§3.1): qdrant's own fusion returns ranks alone, and the cut of §3.7 needs each list's score. Embedded mode answers a batch with filters as the server does — checked with `qdrant-client` 1.20.0 on 2026-11-29 — so the three modes run one code path; the backend requires that version or later.
- **Payload indexes** on the fields of §3.4, `source` as a tenant index on a server. Embedded mode has no use for them, and qdrant warns when one is asked of it: the backend creates none there.
- **Scale.** Embedded mode searches by brute force, and qdrant warns past 20,000 points. A project's spec and docs are thousands to tens of thousands of chunks, as §3.4 measured — the window chooses which —, and a team's memories add to them: the server is the answer past the mark, and `cortex-memory status` says when a collection nears the mark.
- Snapshots, quantization and the rest stay with qdrant: reachable on the server with its own tools, never part of the contract.

### 3.6 Embedders

- **Local, the default**: fastembed — ONNX on the CPU, no PyTorch, no GPU. The default model is the bench's choice (phase 3) among the four multilingual models fastembed 0.9.1 serves — `intfloat/multilingual-e5-large` (1024 dimensions, 2.24 GB), `sentence-transformers/paraphrase-multilingual-mpnet-base-v2` (768, 1.0 GB), `minishlab/potion-multilingual-128M` (256, 0.51 GB), `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384, 0.22 GB): the best recall@10 on the gold set, with a query embedded in under 100 ms on CI's Linux runner. Of two setups — a model and its window — whose difference is not significant (§3.9), the one with fewer points on the reference corpus wins, then the smaller model. The number lands in the docs, from measurement.
- **The sparse encoder** is fastembed's BM25 (`Qdrant/bm25`) — its stemmer is set per language, so the bench measures it with French and English text alike — chosen by the same bench; `Qdrant/minicoil-v1`, trained on English alone, is measured as a control, never a candidate. Hybrid ships on if it beats dense alone on recall@10 in the identifiers bucket, significantly, and is not inferior to it on the other three buckets taken together — the lower bound above −15 points. A test that does not pass proves no harm of hybrid: the contributor who carries the record then decides from the recorded numbers — hybrid on, or `sparse` off and the capability unused — and the decision is written with them in `docs/memory/bench.md`.
- **External, optional**: any endpoint that speaks the OpenAI-compatible `POST /v1/embeddings` — OpenAI, Mistral, a local Ollama or vLLM, a gateway. Called with the standard library's HTTP client; its key is read from an environment variable whose name the configuration gives, never from a file. Choosing it sends the indexed text to that endpoint, and the docs say so where it is set.
- **Models download once**, into the data folder's `models/`. A machine with no network is given a folder (`CORTEX_MEMORY_MODELS`); the image carries the default model already.
- **A shared store has one embedder.** The service computes every vector it stores, from text: a client never sends vectors. Two developers on one server cannot mix models. With `CORTEX_MEMORY_URL` set, the embedder settings are the server's; a client that sets them too is refused, naming the server's model from its `status`.

### 3.7 Search

`search(query, limit, where)` embeds the query, searches, and returns hits with their payload and text. Two rules hold for every caller:

- **A cut reads each list's numbers, never the fused score**, whose scale is ranks: a hit is kept when its `dense_score` reaches a threshold *t*, **or** its `sparse_rank` is within *r* **and** its `sparse_score` reaches *s*. The second keeps what only the words find — a command's name, an error code — which a cosine may score low; its score keeps a query with no answer from always returning the sparse list's *r* first hits: the sparse branch keeps nothing for a query whose words match nothing — the dense branch still keeps what reaches *t*. qdrant computes the IDF from the whole collection, every source in it: a `sparse_score` moves as sources are indexed, so *s* holds for one collection on one machine — a local service's collection holds every project the machine indexed —, never as an absolute. The bench therefore measures a relative cut too, `sparse_score` over the query's best sparse score, which the collection's size moves less — with an absolute floor under it, since the ratio of the first hit is 1 by construction: a query of common words still returns hits scored near zero; #39 chooses between them from the numbers. The values are #39's to set, with every token budget (`memory.recall.min_score`, `memory.recall.max_tokens`): the engine returns what it found, ordered, with the numbers needed to cut it.
- **The bench gives the defaults**: for each model, precision and recall on the gold set against *t*, *r* and *s*, and the share of questions with no answer that return nothing — measured on a collection holding the gold corpus alone, and again with a second, unrelated corpus indexed beside it, the drift of *s* and of the relative cut between the two recorded — so that #39 picks its defaults from a curve, not a guess.
- **Results name their source** — `source`, its role, `path`, `heading`, `spec_version` — so an agent can open the file and quote it, and a reader can check it.

### 3.8 The component — `cortex-memory`

A directory of the repository, `memory/`, built as the distribution `xodlabs-cortex-memory`, importing `cortex_memory`, Python 3.11 or later. It depends on `xodlabs-cortex-core`, `qdrant-client` 1.20.0 or later, `fastembed`, and the MCP SDK (`mcp` 2.3 or later, below 3), for its streamable HTTP transport. Its command:

| Command | Does |
|---|---|
| `cortex-memory index [--rebuild] [--drop-stale] [--drop-source …] [--docs …] [--source …]` | indexes the sources of the project at the working directory (§3.4), and those `--source` adds, incrementally |
| `cortex-memory search <query> [--limit N] [--layer …] [--service …] [--class …] [--json]` | searches it — a layer or a service turned into its sources; `--json` for scripts and, later, the cockpit |
| `cortex-memory status [--json]` | collections, models, points per source and class, size on disk, the service |
| `cortex-memory serve [--host] [--port]` | runs the service in the foreground — the image's command |
| `cortex-memory mcp` | the agent's tools over stdio, for one IDE that declares it by hand |
| `cortex-memory bench [--embedder …] [--answers]` | the bench (§3.9) |

Run without a tool: `uvx --from xodlabs-cortex-memory cortex-memory …`, or `pipx install xodlabs-cortex-memory`.

**Settings**, until #431 maps the cascade onto them:

| Setting | Means |
|---|---|
| `CORTEX_MEMORY_HOME` | the data folder (§3.3) |
| `CORTEX_MEMORY_DOCS` | the docs roots, for a local index (§3.4) |
| `CORTEX_MEMORY_SOURCES` | checkouts of repositories added to the project's sources — a documentation repository (§3.4) |
| `CORTEX_MEMORY_REF` | on a server, the ref each source is held at (§3.4) |
| `CORTEX_MEMORY_URL` | a server: when set, every command is its client, and nothing local starts — local sources and a developer's own files are then not searched; routing each layer to the server or the local service is #431's |
| `CORTEX_MEMORY_TOKEN`, `CORTEX_MEMORY_INDEX_TOKEN` | a server's read token and its index token (below) |
| `CORTEX_MEMORY_EMBEDDER` | `local`, the default, or `openai-compatible` |
| `CORTEX_MEMORY_EMBEDDER_URL`, `CORTEX_MEMORY_EMBEDDER_MODEL`, `CORTEX_MEMORY_EMBEDDER_WINDOW`, `CORTEX_MEMORY_EMBEDDER_KEY_ENV` | the external embedder, its window in tokens (512 by default), and the name of the variable holding its key |
| `CORTEX_MEMORY_MODELS` | a folder of models, for a machine with no network |
| `CORTEX_MEMORY_QDRANT_URL`, `CORTEX_MEMORY_QDRANT_KEY_ENV` | a qdrant server behind the service, and the name of the variable holding its key |

Each has a flag of the same name, but for the tokens and keys: a flag would show them in the process list and the shell's history. A token is read from its variable, or from a file its `_FILE` variable names.

**The service** is the only process that opens the store, for two reasons: embedded qdrant admits one process on its folder (§3.5), and a model takes seconds to load, which a service pays once rather than every command. It speaks two things over HTTP:

- **MCP**, streamable HTTP at `/mcp`, the tools an agent sees. Nothing an agent sees writes:
  - `search(query, sources, limit = 8, class = [])` — `sources` the sources to search in (§3.4), each with its checkout's path when the service is local, and its role in the project — `spec`, `team`, `service` and its alias, `developer`, `docs` for a documentation repository a project added (§3.4); `limit` at most 50; `class` `cascade`, `docs` or both. It returns the hits, each with `text`, `source`, its role, `path`, `heading`, `class`, `spec_version`, `score`, `dense_score`, `sparse_rank` and `sparse_score`. A filter on a layer or a service is the caller's: it names fewer sources.
  - `status(sources = [])` — the version, the API version, the model, and per source its points per class and its last indexing.
- **An indexing API**, JSON at `/v1/`: list a source's sections with their keys — path, heading path, occurrence — and hashes; locally, upsert and delete sections; on a server, push a commit with the source's full list of keys and hashes, and the text of the sections the server lacks (§3.4, *Pushing to a server*). `cortex-memory index` pushes only what changed. Agents never see it.

**Its life, locally.** Every command but `serve` — `index`, `search`, `status`, `mcp` — joins the local service through `service.json`, and starts it, detached, when none answers. Checking, starting and waiting for the service to answer happen under an exclusive lock that the system holds on the data folder's `service.lock` — `fcntl.flock`, `msvcrt.locking` on Windows — and releases when its holder dies, so a command that crashed never leaves it taken: of several commands started at once, one starts the service, and the others wait for it and join it. `cortex-memory mcp` is a relay: stdio on one side, the service on the other, so an IDE holding it open never holds the store. A `service.json` whose process is gone, or whose service does not answer `status` with the token and the instance id it records, is stale: it is removed, and a service started. The service answers `status` as soon as it listens, before its model is loaded, so that joining it never waits seconds; a search waits for the model. The service stops after 30 minutes without a request; the next command starts it again. #431's `cortex mcp` reuses this lifecycle as it is.

**The sources, per call.** One local service serves every project of the machine. `cortex-memory mcp` resolves the sources of the project from the directory the IDE starts it in (§3.4) and sends them with every call, each with its checkout's path; a caller of `/mcp` names them. The service maps each source to that checkout, and searches the points of that pair — source and `ref` — alone: two worktrees of one remote never answer for each other, nor count twice in `status`. A local service re-reads, before a search, what changed in each local checkout of those sources since the last one — files modified, added, removed — at most once every 30 seconds. A server cannot see a developer's files: what it holds is what was pushed.

**Access, locally.** It binds `127.0.0.1` on a free port. Every request — `/mcp` and `/v1/` — carries the bearer token of `service.json`, and one without it is refused. `service.json` is written mode 0600; on Windows, in the user's profile, whose access list admits that user alone. A request whose `Host` is not the loopback address and port, or which carries an `Origin` header, is refused: a web page cannot reach the service through the browser. The service sets the SDK's `TransportSecuritySettings` itself — DNS-rebinding protection on, the allowed hosts the loopback address and port, the allowed origins none — and never relies on the SDK's default, which differs between its server classes; `/v1/`, the service's own code, makes the same checks, and the tests send each refused request to both. As a server, the tokens guard it, and a request carrying an `Origin` is still refused.

**Access, as a server** — the image. It refuses to listen beyond the loopback without two tokens: `CORTEX_MEMORY_TOKEN`, which opens `/mcp`, and `CORTEX_MEMORY_INDEX_TOKEN`, which opens `/v1/` too. A developer's IDE holds the first; whoever indexes the ref — CI on the default branch, or a person — the second. One server serves one team, and every holder of the read token reads every source on it; who sees which memory — private, team — is #39's and #430's. TLS is a reverse proxy's: plain HTTP stays on a private network.

**The image**, `ghcr.io/xod-labs/cortex-memory`, installs its dependencies from a lock committed beside its `Dockerfile`, versions and hashes pinned — a tag pushed once holds what it was built with, and the lock counts as the `Dockerfile` does (§3.10). It runs `serve` with its data on a `/data` volume and the default model inside:

```bash
docker run -v cortex-memory:/data --env-file memory.env -p 127.0.0.1:6390:6390 ghcr.io/xod-labs/cortex-memory:0.1
```

It speaks to an embedded store in its volume, or to a qdrant server of the team's (`CORTEX_MEMORY_QDRANT_URL`).

### 3.9 The bench

The bench is how every choice of this record is made, and how the next records are checked.

- **A gold set**, `memory/bench/gold.jsonl`, drawn from this repository and from a French corpus committed for the bench, `memory/bench/corpus/fr/` — this repository holds no French. The corpus is written for it by the maintainers, a French rewriting of a part of this repository's docs, under the repository's licence, Apache 2.0: no text from elsewhere. French questions on English text target only sections that have no French rewrite, so that a retriever returning a French twin is never scored wrong. At least 100 questions, and at least 25 in each of four buckets: French questions on French text, English on English, French questions whose answer is written in English, and identifiers — a configuration key, an error code, a command, a reference such as "ADR-013 §3.6" — asked in either language. A question whose answer hinges on an identifier is in that bucket, whatever its language: the buckets do not overlap. Each question carries a paraphrase, measured beside it and resampled with it by the bootstrap — never counted as a question of its own —, so that a setup matched to one wording shows a gap between the two. Each question names the sections that answer it — path, heading path and occurrence, the key of §3.4 — and a reference answer of a few lines. Written by hand, reviewed like code; a question whose answer moves follows it.
- **Retrieval**, deterministic: recall@5, recall@10 and MRR for a retriever — counting the distinct gold sections among the first k hits once hits are folded to their section, so that three chunks of one section count once, and a file the stem match returns counts as every section of it, the same way for every retriever — plus the time to index and to query, and the size on disk. Three baselines frame it: **the stem match**, what an agent of the runtime finds by name today; **a lexical BM25** in the standard library, what any search would do without a model; and **perfect retrieval**, recall 1 by construction, which the answers level uses.
- **The gate.** The engine earns its weight only by beating BM25: phase 3 is accepted when the chosen setup is **superior** to BM25 on recall@10 in the bucket of French questions on English text — the lower bound of the difference's interval above zero —, and **not inferior** on French and English questions on text of their own language, taken together — at least 50 questions, that lower bound above −15 points: 50 paired questions give an interval near ±11 points when the setups disagree on a fifth of them, and the margin leaves room for more disagreement. French questions on English text are where words alone fail by design, and where a model must show its worth; the pooled test only guards against a clear loss. **Each bucket is sized from phase 1's numbers**: once BM25's recall is measured on a first draft of the gold set, the harness simulates the paired bootstrap and sets each bucket's size — at least 25 — so that the test it carries passes with 80% probability at the effect it is meant to show: 20 points on French questions on English text, 20 points of hybrid over dense on the identifiers, no loss on the pooled buckets. The sizes and the simulation land in `docs/memory/bench.md`. The identifiers bucket constrains hybrid's verdict alone (§3.6): words win there by design, and a dense setup is not refused for it. If no setup passes, phase 3 stops there: the contributor who carries the record decides — go on all the same, or revise this record — and writes the decision with its numbers in a §9, *Amendments*, added for it, before phase 4 starts.
- **Significance.** With 100 questions, one point of recall is noise: its standard error is near 4 points. Every choice compares two setups on the same questions by a paired bootstrap — 10,000 resamples, a 95% interval of the difference — and a difference whose interval holds zero chooses nothing.
- **Per bucket.** Each number is reported for each bucket. A bucket's 25 questions give an interval near ±15 points, narrower as two setups agree on more of them: a bucket decides only a large difference — the gate's superiority on French questions on English text, hybrid's on the identifiers (§3.6) —, non-inferiority is tested on pooled buckets, and the sizes come from phase 1's simulation; every finer choice is made on all the questions.
- The corpus and the gold set are in French in part: phase 1 excludes them, by path, from the English-only check (`bin/check-english.sh`).
- **Answers**, optional (`--answers`), run by hand, never in CI: a model answers each question three ways — with no context, with the gold sections, with what the retriever returned — and a judge scores each against the reference answer. The judge is pinned: its model id, its rubric (`memory/bench/rubric.md`), three runs a question, the median kept, all written with the results. These are MeMo's two bounds: the retriever's score is placed between them.
- **Thresholds**: precision and recall against the cut of §3.7 — *t*, *r* and *s* swept —, for each model; the gold set also holds questions whose answer the corpus does not hold, outside the buckets and left out of recall, which the cut should leave empty.
- **Results** are a table in `docs/memory/bench.md`: the date, the commit, the models and the chunk size each was given, each number measured. A release that changes the default model, the fusion or the overlap records a new line, and the reason.
- CI runs the bench on the test embedder, to keep the harness working. The real models run by dispatch (`memory-bench`), on Linux.

### 3.10 Distribution and versions

- **Two distributions on PyPI**: `xodlabs-cortex-core`, at `0.1.0` — the version its `pyproject.toml` carries, the first above the placeholder of #86, as ADR-007's entry of 2026-11-20 has its dependents require — and `xodlabs-cortex-memory`, at `0.1.0`, whose name a placeholder reserves first, the way #86 did.
- **Each has its own version, by semver**, set in its `pyproject.toml` by the pull request that changes it. Below `1.0.0` a minor marks a break, as semver allows, and a dependent pins the minor: the component requires `xodlabs-cortex-core>=0.1,<0.2`. A Cortex release publishes only a version PyPI does not hold yet — a distribution whose version did not move is not built again — and pushes the image when the component's version or the core's moved, under a tag naming both — `<component>-core<core>`, `0.1.0-core0.1.0` — never twice, moving the component's `X.Y` tag to it; the release gate (ADR-009 §3.2) refuses a release in which a distribution's files changed since the previous release of its line — the highest `X.Y.Z` published on it — while its version is one PyPI already holds, naming the file to move. A distribution's files are those built into its wheel; the component's also count its `Dockerfile` and the image's lock, which only its image holds. The core's files do not count for the component: its wheel requires the core by a range, and a new core reaches it through PyPI. Only the image, which holds a core, follows the core's version, in its tag — the core moves often: four of the nine releases from 1.8.2 to 1.10.0 changed its code. The release note lists the versions it ships.
- **A pre-release** of Cortex publishes to TestPyPI only, and only the distributions whose version the release moves — a version PyPI does not hold yet — each as a development release of that version numbered by the run — `0.2.0.dev<run number>` — unique for every run, and sorting before `0.2.0`. When the core moves too, the candidate's component requires that core exactly (`==`). A distribution not moved is the one PyPI already serves, and the candidate is tested with it. The image is pushed under the candidate's tag only, built from the same rule — the component's version, a development one when it moved, and the core's: `0.2.0.dev41-core0.1.0`, or `0.1.0-core0.1.1.dev41` when the core alone moved.
- **The version check runs on the candidate too**: a job of `release.yml`'s candidate run (ADR-009 §3.7) compares its `release/**` branch with the tag of its line's previous release, as the gate compares a pull request with its base. Files changed under an unmoved version fail the candidate, before they reach the release.
- **Publication follows the release, and its guard.** A new workflow, `memory-publish.yml`, runs on the release's `published` event (ADR-009 §3.4): the tag's own file, with the tag as its ref, as the guard runs. Its first job waits for the release guard's run on that tag (ADR-009 §3.5), and the next ones run only if it succeeded: nothing is published for a release the guard reports. A guard run cancelled — one started by hand took its place — is no success either: the publication is run again once a guard run on the tag passed. Then, from the tag, it builds both wheels and the image (`linux/amd64`, `linux/arm64`), attests them like the other assets, and publishes them — PyPI by trusted publishing from the `pypi` environment, the image to the GitHub Container Registry under its tag and the component's `X.Y`. Nothing is published for a release never published. The wheels and the image are attested, never attached to the release: it is immutable, and the guard expects its seven assets.
- **What the repository cannot set**, and phase 4 lists in `docs/memory/` before the first publication, each a maintainer's step:
  - the placeholder reserving `xodlabs-cortex-memory`, published by `pypi.yml` as #86's was;
  - both names reserved on TestPyPI too;
  - a trusted publisher on PyPI for each distribution — and on TestPyPI — naming this repository, `memory-publish.yml` and its environment;
  - the `pypi` environment's deployment policy, which admits `main` alone today: it must admit the release tags;
  - the image's package on the GitHub Container Registry, made public and linked to this repository after its first push.
- **A failed publication burns nothing.** The GitHub release is already whole; the workflow is run again on the same tag, and skips what PyPI or the registry already hold. Wheels are built with `SOURCE_DATE_EPOCH` set to the tag's commit time, and compared with what PyPI holds by their `RECORD` — the paths and hashes inside the wheel — never by their bytes: a version held with other contents fails the run. Only a wheel published wrong would need a new version: PyPI never takes a version twice.
- **The binary is untouched.** Its assets, its signature (ADR-015) and its size do not change. `cortex_core/__init__.py` does not import `cortex_core.vectors`, and a test holds that the CLI imports nothing of it.
- **Compatibility**: the service answers `status` with its version and the version of its indexing API (`1`). #431 checks it.

### 3.11 What does not change

- `cortex`, its commands, its keys, the files it writes: none of them. A project that never runs `cortex-memory` sees no difference with 1.10.0.
- The runtime (ADR-002) does not use the engine yet.
- Nothing of the engine reaches git: no index, no model, no `service.json` in a project.

## 4. Phases

### Phase 1 — The bench

The gold set and its French corpus, excluded by path from the English-only check; the harness, which measures any retriever given as `(query, k) → sources`; the three baselines — the stem match, BM25, perfect retrieval; the `--answers` level; `docs/memory/bench.md` with today's numbers. **Accepted when** the harness reports recall@5, recall@10 and MRR for the three baselines on the gold set, run twice with the same numbers, each bucket is sized by the simulation of §3.9, and the answers level has been run once by hand with its results recorded.

### Phase 2 — The interfaces

`cortex_core.vectors`: the protocols, the dataclasses, the filter, `InMemoryVectorStore`; the test embedder; the contract suite; the section splitter, the chunker and the indexer of §3.4, over the reference store. **Accepted when** the reference store passes the contract suite, the core still imports the standard library only, an index of this repository rebuilt twice gives the same ids, an unchanged file is not embedded again, and a matrix of remotes — scp-like, `ssh://` with and without a port, `https://` with credentials, a host in capitals, a trailing `/`, with and without `.git`, a local path — gives one source for each repository and none for the local path.

### Phase 3 — qdrant and the embedders

The qdrant backend in its three modes; fastembed, dense and sparse; the OpenAI-compatible embedder; the bench run on each candidate. **Accepted when** qdrant passes the contract suite embedded, in memory and against a server in CI, on Linux, macOS and Windows for the embedded mode; the default model and hybrid's verdict are chosen from recorded numbers; and the chosen setup passes the gate of §3.9 against BM25 — or, when none does, the decision of §3.9 is recorded in §9.

### Phase 4 — The component

`cortex-memory` and its commands; the service, its lifecycle, its MCP tools, its indexing API and its tokens; the image; the publication workflow of both distributions and of the image; each distribution's version and the gate's check; the docs — `memory/README.md`, `docs/memory/`. **Accepted when** `uvx --prerelease allow --find-links <the candidate run's wheels> --from xodlabs-cortex-memory==<candidate> cortex-memory`, every other dependency from PyPI, indexes and searches this repository — as the source `github.com/xod-labs/cortex`, its spec being a checkout; a second command, and an IDE declaring `cortex-memory mcp`, both go through the one service the first started; a local request without the token, with a foreign `Host` or with an `Origin` is refused; eight commands started at once leave one service, which all eight joined; a stale `service.json` is replaced; the image refuses a request without a token and an index call with the read token, and serves each with the right one; a 2.B workspace whose team folder and a service are repositories of their own indexes each as its own source — the team's repository with the roles, capabilities and workflows at its root, a service's Ansible `roles/` read as no cascade, a team's repository with neither file reporting the custom additions it skipped — and the root's files as a local one; two workspaces reading one repository index the same sections of it; a documentation repository whose `cortex-memory.toml` names its docs roots, added by `CORTEX_MEMORY_SOURCES`, is searched with the project's sources, and two pushers of one of its commits send the same list; a source in a checkout behind its remote, on another ref or at a commit older than the server's is skipped, saying why, and a local source or a developer's own file is never pushed; two pushes racing from one commit leave the server at that commit, the second answered `409`, then finding the first's; a push of thousands of sections behind a proxy that waits 60 seconds completes as a task, and one killed halfway leaves the previous commit recorded and, run again, no duplicate point; a ref force-pushed is refused until `--drop-source`, after which the next push fills it; an uncommitted change and an ignored file, both on disk while a push runs, never reach the server; and a release candidate's publication, once its guard passed, reaches TestPyPI and the registry under its candidate tag, a second run of a release's publication skips what is there, and a candidate whose distribution changed under an unmoved version fails.

## 5. Consequences

### Positive

- **Agents can find by meaning** what they found by name, in the spec, the team's layers and the docs — useful on its own, before any memory exists.
- **Every choice is a measurement.** The bench chooses the model and the fusion now, and checks the next records against the same gold set.
- **Swappable.** A backend is a class that passes the contract suite; an embedder, a class with two methods.
- **Nothing is lost by dropping an index**, and nothing secret is in one: it is rebuilt from files.
- **The binary stays what it is**: one file, standard library, signed.

### Negative

- **A second thing to install.** A developer who wants the engine runs `uvx` or Docker. #431 hides it behind `cortex mcp`; 1.11.0 does not.
- **Heavy dependencies**, in the component: onnxruntime's wheels, a model of up to 2.24 GB on first use, if the bench picks the largest. They trail new Python versions, so the component may lag the latest Python CI runs on.
- **PyPI and a container registry become release targets**, with their own failure modes and a maintainer's approval on each publication.
- **The bench's gold set is work to keep**: a question whose answer moves must be moved with it.

### Neutral

- The multi-provider record (#40) will absorb the external embedder.
- qdrant's own features — snapshots, quantization, clusters — stay reachable on a server, outside the contract.

## 6. Alternatives considered

| Option | Why not |
|---|---|
| **The engine inside the binary** | Hundreds of megabytes of native code per platform, in a tool that must stay one small, signed file (ADR-008). Arbitrated on 2026-11-29. |
| **A frozen binary for the component** | One more build matrix to sign and ship; `uvx`, `pipx` and Docker already isolate it. Arbitrated on 2026-11-29. |
| **Every command opens the store itself** | The second command fails on qdrant's lock while the first runs — an IDE's session holds it for hours — and each pays the model's loading. The service exists for both. |
| **pgvector first** | Needs PostgreSQL on every developer's machine; qdrant runs embedded. pgvector stays a backend the contract welcomes. |
| **Chroma first** | Embedded too, but no sparse vectors to fuse, and a server mode with less filtering. |
| **sqlite-vec** | Needs loading a native extension into SQLite, which several Python builds forbid — macOS's system Python among them. |
| **An API embedder by default** | Sends every indexed line to a third party, and needs a key before anything works. It stays an option. |
| **Clients compute vectors for the server** | Two developers with two models would mix vectors in one collection. The service embeds. |
| **One collection for every model** | Scores of two models do not compare. One collection per model. |
| **Shipping without a bench** | The model and the fusion would be guesses, and #39 could not tell a better recall from a worse one. |

## 7. Follow-ups (out of scope for this record)

- **#431** — the entry: `cortex mcp` in the binary, the `memory.*` keys of the cascade, the registration in each tool, `cortex search` — reusing the local service's lifecycle of §3.8 as it is. 1.12.0.
- **#39** — memories, their store, recall and token budgets, observation, consolidation, promotion to the spec. 1.13.0 and 1.15.0.
- **#430** — the collective decision on shared memories. 1.14.0.
- **#40** — the multi-provider abstraction, which absorbs the external embedder.
- **Reranking** with a cross-encoder, measured by the bench when recall@10 is good and the order is not.

## 8. References

- [#38](https://github.com/xod-labs/cortex/issues/38) — this record's epic, and its arbitrations of 2026-11-29
- [MeMo: Memory as a Model](https://arxiv.org/abs/2605.15156), arXiv 2605.15156 — the two bounds of §3.9
- [qdrant](https://github.com/qdrant/qdrant) and [qdrant-client](https://github.com/qdrant/qdrant-client) — local mode, hybrid queries, tenant indexes
- [fastembed](https://github.com/qdrant/fastembed) — ONNX embedders, dense and sparse
- [ADR-003](ADR-003-persistence-state-layer.md), [ADR-007](ADR-007-cortex-core.md), [ADR-008](ADR-008-cortex-binary.md), [ADR-009](ADR-009-release-cycle.md)
- [docs/process/adr-implementation.md §10](../process/adr-implementation.md#10-size-and-review-budget) — the size and the budget

## 9. Amendments

### 2026-12-27 — a second bench, another default model

The four phases were written and their reviews had not begun. The maintainer asked for a bench beyond fastembed's own list, then decided with its numbers, which [the bench](../memory/bench.md) records.

- **The default model is `ibm-granite/granite-embedding-97m-multilingual-r2`** (384 dimensions, 0.4 GB), with BM25's French stemmer (§3.6). The choice is no longer held to the multilingual models fastembed serves: a model outside its list is declared to it from its ONNX files, still on the CPU and with no PyTorch. `MongoDB/voyage-4-nano` and `hotchpotch/bekko-embedding-v1-a8m` join the local models the same way; the first four stay.
- **A model declared this way is pinned** to a commit of its repository, and downloaded into a folder that names it. Another commit is another entry. `fastembed` is required below 0.10: a minor may load or pool a model otherwise, and move its vectors.
- **Hybrid is on** (§3.6): granite passes the gate of §3.9 on the gold set only with BM25.
- **A choice among many is confirmed on questions it was not made on** (§3.9). `memory/bench/holdout.jsonl` holds 128 of them. They confirm or refuse a choice; they never make one.
- **The confirmation did not pass, and the maintainer kept granite.** The rule set beforehand asked granite − e5-large, on those questions, for a mean above 0 and a lower bound above −0.05; it is −0.020 [−0.053, +0.012]. Granite passes the gate of §3.9 there, and over both sets the bench separates neither from the other: +0.014 [−0.010, +0.037]. Granite is the default for its speed and its size, and because a company maintains it, where an individual publishes bekko. It is to be judged in use; the other models stay one setting away.
- **Changing the model is one setting and `cortex-memory stop`** (§3.8), a new command: a running service keeps its model, a command whose settings differ says so, and an IDE's relay joins the next service.
- **An embedder with no tokenizer estimates** a token per five letters of a word, per digit and per sign, and keeps a quarter of its window spare (§3.4 said four characters a token, which passed the window of several models). A text the endpoint still refuses is sent again, cut, and the service's log says so.
- **An external embedder is given its model's prefixes and a timeout** (§3.6, §3.8): `CORTEX_MEMORY_EMBEDDER_QUERY_PREFIX`, `CORTEX_MEMORY_EMBEDDER_DOCUMENT_PREFIX` and `CORTEX_MEMORY_EMBEDDER_TIMEOUT`, 60 seconds by default. The documents' prefix is part of the model's id, since it changes the vectors stored. Requests follow the endpoint's pace, and a busy one is asked again.
- **§3.4 misread fastembed**: it truncates the two `paraphrase-multilingual` models at 128 tokens by its own configuration, not at 512. The engine sets the truncation to the window it is given, as phase 3 measured.

### 2026-12-27 — changing model, and what is left open

Two models' vectors cannot be compared, whatever the interface: each has its own space and its own dimension, and cuts chunks by its own tokens. A new model therefore embeds every text again. What can change is who waits for it. #431 takes two points, for 1.12.0:

- **Index in the background.** Today a search re-reads the checkouts first (§3.8), so the one that follows a change of model waits for the whole index — longer than the client does, on a large workspace. The previous model is to answer until the new collection is full, and BM25 alone during a first index.
- **Read vectors back from a store.** `VectorStore.points` gives payloads only. With the vectors too, another backend is filled from the first one, with no embedding.

Left open, with no release:

- **What a model's collection costs once it is no longer used.** Embedded qdrant loads every collection of its folder into memory when it opens. Measured on 8,700 chunks, with vectors made up at each model's dimension:

  | Collection | Disk | Memory, on opening | Opening |
  |---|---|---|---|
  | granite, 384 dimensions | 68 MB | 325 MB | 1.2 s |
  | e5-large, 1,024 | 108 MB | 636 MB | 2.1 s |
  | voyage-4-nano, 2,048 | 187 MB | 1,130 MB | 3.4 s |
  | the three, in one folder | 364 MB | 1,464 MB | 5.0 s |

  `index --drop-stale` frees it, and going back then embeds everything again. One folder per model would leave the disk as the only cost.
- **A family that shares one space.** Voyage says its four Voyage 4 models do: the large one, through its API, could index what voyage-4-nano searches locally. It sends the indexed text out, and neither the claim nor the quality was tested here.
- **An adapter from one space to another** is set aside: the documents stay encoded by the old model, so most of what the new one brings is lost.
- **BM25's English stemmer** did better than the French one with granite on the held-out questions, not clearly over both sets ([the bench](../memory/bench.md)). To look at again in use.
- **The cut** (§3.7) is weak with granite as with e5: #39 sets it.

### 2026-12-28 — the first review of the code

The first review pass on the five pull requests found the text above silent, or wrong, on the points below. The maintainer decided the first two on 2026-12-27.

- **The answers level is run with #39** (§3.9, §4 phase 1), not once in phase 1. It needs a paid endpoint, and no choice of this record waits for it: the default model, hybrid and the gate are decided by retrieval. #39 sets the cut, which only answers can judge. The harness, its rubric and its tests ship here.
- **The budget** is 140 commits, and three review passes on the code beside the three spent on the text.
- **What a developer's own files are** (§3.4): beside those in no repository, the cascade's files that a repository ignores — a `project-context.md`, an ignored `agents/`. They are a local source at that repository's root. A symbolic link inside a source is never followed: it may lead out of the repository.
- **A project's repository names no folder out of the project** (§3.4): neither by a link it tracks — `agents`, `cortex` —, nor by a `cortex.toml` or a `cortex.local.toml` it tracks. A clone would choose what is read on the machine, and pushed from it. What git does not track is the developer's, and leads anywhere; Cortex's store is followed always.
- **A copy of the spec in a project** (`mode = "copy"`) is the source `cortex-spec@<version>`, apart from the source whose folder holds it and from the copies of other projects: it may have been changed there. It is never pushed; a push sends that version from Cortex's store, or says that the store has none (§3.4).
- **A remote's query and fragment are dropped** with its credentials. A URL whose password holds a `/` as it is cannot be told from its path: the source is then local (§3.4).
- **Git runs nothing that a repository's files name** (§3.4): a clone can hold a bare repository whose configuration names a command, and git reads it. The engine asks git only of the nearest folder that holds a `.git`, with `core.fsmonitor` off.
- **A source that cannot be read keeps what the index had of it** (§3.4): one of its files does not open, or git refuses its repository — another user's, a broken configuration. `index` names it and reads the others; a search that names it is refused, with the reason. It is never read as a plain folder, where the files git ignores would be indexed.
- **The docs roots a local `index` is given hold until the next** (§3.4): a search that re-reads the checkout uses them. Those of the environment that started the service are never used.
- **A push compares classes too, and waits** (§3.4): a section whose class changed is sent like one whose text did, and a pusher answered `409` by a push still running waits for it, then starts from what it leaves. The ref's commit is asked of the remote, not fetched: every fetch in a checkout, an IDE's too, writes the same `FETCH_HEAD`, where another branch's commit could be read.
- **`index --drop-stale` keeps to what this machine recorded when the store is a qdrant server** (§3.4, §3.8): the checkouts whose folder is gone. Specs, sources it never recorded and other models' collections may be another machine's. A drop asked while an index or a push holds the store waits 10 seconds for it — not at all for a push of the source to drop —, then is refused with `409`, and drops nothing. Locally, it asks each project recorded which spec it reads now: the others go.
- **Joining the service asks it nothing of the store** (§3.8): `GET /v1/status?brief=1` answers while an index runs. A service that is there and does not answer in 5 seconds keeps its `service.json`, and the command names its process; only one whose process is gone, or that answers as another, is stale.
- **The service a command starts runs nothing of the project**: its working directory is the data folder, Python's `-P` keeps the project's modules out, the project's folders are taken off its `PYTHONPATH`, and it is given no server's token (§3.8).
- **A secret goes to one place and into no message** (§3.6, §3.8): no redirect is followed, no proxy stands before the loopback — for the service, an embedder, a judge or qdrant —, a URL that names no host, or holds credentials or a query, is refused, and an error never shows a key, a token or what a library says of a request that held one.
- **The search tool's parameter is `classes`**, not `class`, a reserved word of Python (§3.8). A source that cannot be read is answered `400` with its name, a store or an embedder that fails `502`, a model that did not load included, and an agent reads the same reason.
- **The tag alone chooses the index** (§3.10): `X.Y.Z` goes to PyPI, any other tag to TestPyPI, whatever the release's pre-release box says. A release builds only the distributions it moves, and a candidate requires exactly the core it moves with. An image is pushed by its digest, attested, then tagged, its whole tag last: a run cut short is run again. A tag with no attestation is refused, never attested for another, and a registry that does not say whether the tag is there stops the run.
- **A guard run started by hand is not read** (§3.10): the publication reads the run the release started. After one cancelled or failed, that run's jobs are run again, then the publication's.
- **Two builds of one wheel are compared but for `WHEEL`** (§3.10), which names the tool that built it, and both distributions pin `setuptools`: a new one changes no published wheel.
- **The image is built before it is published** (§3.8): on a pull request that changes it, for both architectures, its model read offline on `linux/amd64`.

### 2026-12-28 — the second review of the code

- **The budget** is 150 commits, decided by the maintainer that day.
- **A link is asked of the repository that holds it** (§3.4), not of the project's alone: a link that a nested repository, a submodule or a clone tracks names no folder out of the project either. A path is followed link by link, as the system opens it, and the link found is compared with those git tracks, never its name: a disk may open one by another case, another form of an accent, or a short name of Windows. A repository git refuses says nothing of its links: they lead nowhere.
- **Git is never a program of the project** (§3.4): Windows looks for a command in the current folder first, where a clone can hold a `git.exe`. The engine asks Windows not to.
- **The service's `PYTHONPATH` holds no folder of the project outside git either** (§3.8): the folders of the workspace a command runs in are taken off it, and those relative to where it runs; the engine's own are kept.
- **The bench on the real models runs monthly too** (§3.9), on the first, not by dispatch alone. By hand, it also tries any model of Hugging Face that has an ONNX file, with no change to the code. Of its numbers, only the default model failing the gate fails it.

### 2026-12-29 — one name is reserved, not two

- **`xodlabs-cortex-memory` has no placeholder** (§3.10), on PyPI or on TestPyPI ([#449](https://github.com/xod-labs/cortex/issues/449)). An index refuses a second *pending* publisher that names the same repository, workflow and environment, even for another project, and both distributions are published by `memory-publish.yml` from the environment `pypi`. So `xodlabs-cortex-core` alone exists beforehand, by #86 on PyPI and by a placeholder uploaded by hand on TestPyPI, and holds the publisher in its settings; `xodlabs-cortex-memory` has the pending one, and its first publication creates it. Until that day the name is not reserved: whoever takes it first has it, and the publication fails. 1.11.0 was published this way. The steps, in their order, are in [the publishing page](../memory/publishing.md).

### 2026-12-29 — a search does not wait for an index (for 1.12.0)

The maintainer decided that day that the two points of 2026-12-27 — *changing model, and what is left open* — ship first and alone, in 1.12.0. The entry they were joined to, #431, follows in 1.13.0 ([ADR-017](ADR-017-memory-entry.md)). On 2026-12-30 they added a third: several models at once. How they work is written here, and the points its review raised were arbitrated the same day: the maintainer accepted this text on 2026-12-30. The release carries no record of its own: its size sheet is in its first pull request ([§10.1](../process/adr-implementation.md#101-the-size)).

§7's numbers move: #431 is 1.13.0; what the models are used for and cost, [#467](https://github.com/xod-labs/cortex/issues/467), 1.14.0; #39, 1.15.0 and 1.17.0; #430, 1.16.0.

- **A search waits 5 seconds at most for a re-read** (§3.8). It still re-reads a checkout at most once every 30 seconds, now as a task: an edit of a few sections is found by the search that follows it, as today, and past 5 seconds the search answers with what the index held. The task goes on; another search joins it and starts none.
- **An index gives way.** Today one lock is held for a whole source, and a batch of 64 chunks takes about 11 seconds at six chunks a second: an edit would wait for whatever is being indexed. The lock is now taken batch by batch, and a batch is cut to about 2 seconds at the pace measured; a section larger than that stays whole. Between two batches, a re-read passes before a first read, and a small source before a large one. One task at a time writes a source, and a drop still waits for it to end.
- **A source read for the first time answers nothing until it is read whole**, decided by the maintainer on 2026-12-30. A source half read would answer as if the rest did not exist. The sources already read whole answer meanwhile — the spec, often, which another project had indexed. With none of them ready, the search says that the index is under way, and returns no hit. This replaces the BM25 alone that #431 had planned. BM25 over a source read whole, quick to build, was weighed again and set aside: a question in French finds little in a spec in English.
- **Each source answers from the last collection that holds it whole.** The service records, for each source, ref and collection, when it was read whole. A search takes, source by source, the collection of the model it wants when the source is whole there; else, among the other local models', the one that was read whole last; else nothing. Lists of different models merge by rank: their cosines do not compare. So a source nobody pushes again, or that cannot be read, holds back no other.
- **An external model never stands in for another.** The search would go to a provider the project did not choose.
- **The answer says what is missing, and how far it is.** Beside `hits`, `indexing` lists each source being read, whether it answers meanwhile, its chunks done and their total, and the time left at the pace so far, once known. It is empty when everything was read. `status` gives the same, and `cortex-memory status` shows it to a person. A team's rules, a small source, are ready before its documentation.
- **A changed section keeps its old text until the new one is written.** Today an index deletes every changed section, then embeds. The deletion moves into the batch that replaces it, just before the write: a run cut short leaves a section missing, which the next one adds, never one that is half old. A section gone from the source, or renamed, has no batch to replace it: it is deleted last, once the rest is written.
- **Several models serve side by side.** Decided by the maintainer on 2026-12-30: the developer chooses a model project by project, and a server the model of what it holds.
  - Locally, a call names its model, and the service loads it on demand: one collection per model, as today. A call that names none, as a 1.11 client's, gets the service's settings. A command whose settings differ from the service's no longer asks for a `stop`. A source that two projects read with two models — the spec — is embedded once for each.
  - For an external model, the call carries all it takes: address, model, window, prefixes, timeout and key. The service inherits the environment of whichever command started it, where a key is found by chance. The key travels on the loopback alone, behind `service.json`'s token; it is kept in memory, and written in no file, no log and no answer. The caller reads it from its variable, or from the file `CORTEX_MEMORY_EMBEDDER_KEY_FILE` names, as a token's: §3.6 allowed the variable alone, which an application started from a desktop often does not see.
  - On a server, `CORTEX_MEMORY_SOURCE_MODELS` names a file that gives a source its model; the others take the server's default. A client still chooses none (§3.6).
  - A model unused for 10 minutes leaves memory. Its embedded store closes with it: each model now has its own folder in `index/`, since qdrant loads every collection of a folder it opens — the cost left open on 2026-12-27. The folder of 1.11 is copied into them once, by the `read` below, with no embedding. Each copy is written beside, and renamed once complete: one cut short is started again. The old folder goes once every copy is in place and opens. A server's sources are whole as `state.json` records them, per collection. `checkouts.json` does not name the collection: locally, a source counts as whole once re-read, which compares hashes and embeds only what is missing.
  - Neither onnxruntime nor the allocator promises to return what a model took: phase 1 measures it first. If a process that drops a model keeps more than 20% of what loading it added, each model runs in a process of its own, which gives everything back when it ends.
  - Cortex sets no limit: what several models weigh together is the machine's to bear. `status` names those in memory.
- **A change of model** follows from the rule above: each source moves to the new model once it is whole there, and the previous one answers for it until then. Both are in memory meanwhile. The previous collection is not updated: a text edited since the change is found as it was. Each hit names its model.
- **On a server, pushes fill the new collection.** `status` names the sources not pushed again since the change.
- **A model still loading** is waited for 30 seconds, then the search is answered `503`, with the model's name and the reason: a first download takes longer than a client waits.
- **A client replaces an older local service.** The API version becomes 2. Joining checks no version today, so a service of 1.11 still running after an update would ignore the model a call names, and answer with its own. The client now stops an older one and starts its own, under the lock of §3.8; it never replaces a newer one. A 1.11 relay an IDE holds open joins the new service at its next call, which it still answers.
- **`VectorStore.read(collection, where)`** yields whole points, as `upsert` takes them; `points` does not change. Filling another store is one written from the other, with no embedding. What is kept of a dense vector is its direction, all that a cosine reads: qdrant normalises what it stores.
- **No command copies a store.** A developer's index holds texts that never leave the machine (§3.4), and a copy to a team's server would send them. A command comes with a second backend, if one does.
- **Versions** (§3.10): `xodlabs-cortex-core` 0.2.0, which gains a method, and `xodlabs-cortex-memory` 0.2.0, which requires it.

Three phases, with [#459](https://github.com/xod-labs/cortex/issues/459) and [#461](https://github.com/xod-labs/cortex/issues/461) beside them. One release is planned. At the end of phase 1, the maintainer looks at what is left of the 60 commits, and decides whether the other two ship with it or after it.

1. **The index in the background.**
   - with the default model and an index that takes minutes, a first search answers in 10 seconds, with the hits of the sources read whole and none of the others, and gives the progress of those; the same search afterwards finds what a finished index finds
   - an index killed midway, then run again, leaves the store an uninterrupted one leaves
   - a one-section edit is found by the next search, as in 1.11.1, also while another source is being indexed
   - after an update, a command replaces the 1.11 service that runs, and a 1.11 relay left open answers its next call
   - what a dropped model gives back is measured on the three systems, before phase 3 is written
2. **The vectors read back, and the previous model.**
   - from a change of model to the end of the index, each source is answered by the previous model, then by the new one, never by both
   - on a server, a source not pushed again is answered by the previous model, and holds back none of the others
   - no external model is asked in place of another: a listening test endpoint receives nothing
   - the contract suite writes one store from another's `read`, and both rank the same hits for the same queries
3. **Several models side by side.**
   - two projects with two models are searched in turn, with no `stop`, and each finds what it finds alone
   - an index of 1.11 is served after the update with no text embedded again, and a copy killed midway loses nothing
   - an external model's key given by a call is in no file, no log and no answer
   - a model unused for 10 minutes gives back at least 80% of the memory that loading it added, on the three systems

### 2026-12-30 — phase 1 of 1.12.0, as written

The text above was silent on the points below.

- **A chunk's payload says how many chunks its section has**, `chunks` (§3.4). An embedded store writes point by point: killed inside a section, it kept the section's hash with some of its chunks, and the next index took it for whole. A section that lacks some is now written again. What 1.11 wrote carries no count, and is trusted as before.
- **Locally, `whole.json` records which sources were read whole**, by collection, beside `checkouts.json`. A drop or a rebuild takes a source off it, and so does an empty collection, as when `index/` was removed by hand. On a server, `state.json` says it already.
- **The five seconds count from the request**, the model's loading included, with one second at least left to the re-reads: a service that starts answers a first search in time too.
- **A checkout is dated by the start of its read**, no longer by its end: an edit made during a long one is found by the search that follows it.
- **A source that cannot be read still refuses the search that names it** (2026-12-28), when it fails within the wait. A read that fails later is told by the `error` of its row.
- **`index` reads its sources side by side**, in the turns of a search's, and never joins a read already running: it waits for it, then reads again, since a file may have changed meanwhile.
- **Every request waits 30 seconds at most for the model**, a push's too; only what runs in the background waits longer.
- **What a dropped model gives back, measured.** The default model loaded, a batch of 64 texts embedded, the model dropped, three times over, on GitHub's runners (`python -m cortex_memory.bench dropped`; by hand, the `memory-bench` workflow with `dropped`):

  | System | Loading and embedding add | Kept once dropped | Kept once the allocator is asked for its free pages |
  |---|---|---|---|
  | Linux, x86-64 | 2.1 GB | 25% | 1% |
  | macOS, arm64 | 1.8 to 2.0 GB | 33 to 39% | 17 to 24% |
  | Windows, x86-64 | 1.7 GB | 1% | cannot be asked |

  macOS passes the 20% set above, even when asked. In phase 3, each model therefore runs in a process of its own.

### 2026-12-30 — phase 2 of 1.12.0, as written

- **A model's id is known before it loads**, from the settings: its collection too, and so which sources it already holds.
- **The previous model answers while the new one loads.** The 30 seconds, then `503`, are for a search that nothing else can answer. A new model that failed to load refuses the search, with its reason: answering with the old one would hide it.
- **The previous model loads at the first search that needs it**, which waits for it 30 seconds, as for any model: started cold, a service loads both at once. Past them, its sources do not answer that time: each has a row in `indexing`, with `answers` false, no `done`, and the reason as its `error`. One that cannot load holds back no other source, and `status` warns of it.
- **A source that only an external model holds** has such a row on a server, until it is pushed again. Locally it is being read, and its row says so.
- **Two lists merge one hit each in turn**, the wanted model's first.
- **A rebuild takes a source off its own collection only**: the previous model answers during it.
- **1.11 recorded nowhere which sources it had read whole.** Locally, the previous model therefore answers for those read since the update.
- **`VectorStore.read` promises no order**, and an empty sparse vector may come back as none: a server gives neither back.
- **Core moves to 0.2.0**, and the component requires `>=0.2,<0.3` (§3.10).

### 2026-12-30 — phase 3 of 1.12.0, as written

- **Every model runs in a process of its own**, an external one too, with the sparse encoder beside it. The service writes what loading it takes on that process's input, the key among it, then its requests. It ends with its input, so with the service, even killed. One that dies, as when memory runs out, fails what it was asked, and starts again at the next call.
- **What it gives back**: measured by `python -m cortex_memory.bench dropped`, whose first table is the service's.
- **A model is what loading it takes**, the key included: two keys of one provider are two processes, which share a collection. An entry leaves with its model, and its key with it.
- **A command always names its model.** One with other settings still asks for a `stop` for the two that every model shares: `CORTEX_MEMORY_SPARSE` and `CORTEX_MEMORY_QDRANT_URL`.
- **The default model still loads when the service starts**: the command that started it is about to ask for it.
- **A model that failed to load is tried again** 5 seconds later, at the next call: no `stop` is needed once the network is back.
- **A collection's folder** is named by the start of its model's id and a hash, for Windows' 260 characters. `collection.json`, beside qdrant's files, says what it holds while it is closed.
- **While 1.11's folder is copied**, a search waits 30 seconds, then is answered `503`, and says why.
- **`--drop-stale` drops the collections that read none of the sources last**, but that of the command's model (§3.4 dropped every other model's). With several models, those are in use: a project's own sources keep its model's. After a change of model, the previous one's goes once every source has moved.
- **A server's file** has one `[[model]]` table for each model, with its `sources`. A key is refused in it: `key_env` or `key_file` names where it is. One whose model fails holds back no source of another.
- **`status` loads no model**, and gives each one's memory.

### 2026-12-31 — after the first review of 1.12.0

What a dropped model gives back, measured on the service's engine (`memory-bench dropped`): 94% on Linux, 96% on macOS, 94 to 95% on Windows. The review of the three phases then settled what follows.

- **A call that names no model reaches no external one.** It is refused when the service's is external: *a call that names none gets the service's settings*, above, holds for a local model. A client of 1.12 always names its own; one of 1.11 is to be restarted.
- **A caller finds the service again before each call.** An IDE's relay keeps the one it joined while it answers for itself, whatever its version, and joins or starts another once it is gone. It reads its key's file at each call.
- **On a server too, a new model that failed to load is told, and the previous one does not stand in**: its sources stop answering, with the reason in their row, and the others go on. The previous one is not loaded for them. A model tried again after a failure counts as failed until it loads.
- **A source never read holds back no search that another source can answer**: it is listed in `indexing`, and the search waits the 30 seconds for a model only when a source already read with it is asked for, or when no other answers.
- **The folder of 1.11 goes at once, by a rename.** One found later beside the copies was written by a 1.11 that ran again, from an empty collection. A server takes from it each source that 1.11 recorded since the copy, as 1.11 served it, and drops from the copies what is no longer recorded. What another collection held of such a source at another commit is older, and goes too: 1.11's text answers until the next push, whatever the model wanted. When 1.11's model is external and not the one wanted now, nothing answers until then, and `status` and each search say that the source was not pushed again. What 1.11 itself pushed with two models stays in both collections: it does not record which one it served last, and to drop one could leave a source with no answer ([#486](https://github.com/xod-labs/cortex/issues/486)). When hybrid search was turned on or off meanwhile, one collection cannot hold both: the server keeps the one of the current setting, unless 1.11 recorded nothing. The sources of the other are to be pushed again, and `status` and each search say so until they are. Locally the copies stay, and their sources are read again. A collection is dropped the same way.
- **`--drop-stale` keeps a collection that holds something of a source which none is known to hold whole**: after 1.11, that is every source until it is read again. Two projects that share all their sources still compete: the last one read keeps its collection.
- **A client reads a server of 1.11**, whose `status` says less.
