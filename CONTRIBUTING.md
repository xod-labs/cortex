# Contributing to Cortex

> *"Don't Panic. Read this once. Refer to it forever."* — Arthur Dent

Welcome. This guide takes you from a fresh clone to a merged contribution. If something here is unclear, that's a bug — open an issue.

## 🧭 Quick orientation

Cortex is a **framework of AI agents** that host projects use through the `cortex` command: the spec lives once per machine, and a project — a single repository or a workspace of several — pins the version it uses in its `cortex.toml` ([ADR-008](docs/adr/ADR-008-cortex-binary.md)). The contract is mostly Markdown: agents are described in role/capability/personality files that an AI tool reads at the start of each conversation.

| You want to... | Read |
|---|---|
| Understand what Cortex *is* | [README.md](README.md) |
| Find what sits where in this repository | [docs/repository-layout.md](docs/repository-layout.md) |
| Set it up in a project | [docs/getting-started.md](docs/getting-started.md) |
| Add project-specific rules | [docs/extending-layers.md](docs/extending-layers.md) |
| Create a personality theme | [docs/creating-a-theme.md](docs/creating-a-theme.md) |
| Understand a design decision | [docs/adr/](docs/adr/) |
| Deliver a multi-phase ADR | [docs/process/adr-implementation.md](docs/process/adr-implementation.md) |
| Make a first change, from the clone to the pull request | [A first change, step by step](#a-first-change-step-by-step) |

## 🧱 Repository structure (what to touch where)

```
cortex/
├── README.md                          # ← Entry point: keep crisp, do not bloat
├── CONTRIBUTING.md                    # ← This file
├── install.sh, install.ps1            # ← The one-line install of the `cortex` binary (ADR-008)
├── cli/                               # ← The `cortex` command — built into a native binary
├── core/                              # ← cortex-core: the cascade in code (ADR-007)
├── runtime/                           # ← The engine: API, agentic loop (ADR-002)
├── changelog/                         # ← Per-version notes (one .md per release)
├── docs/                              # ← All long-form docs
│   ├── getting-started.md
│   ├── extending-layers.md
│   ├── creating-a-theme.md
│   └── adr/                           # ← Architecture Decision Records (append-only)
├── templates/                         # ← Files `cortex init` writes into host projects
│   ├── bootstrap-instructions.md           # source for any AI tool (single project)
│   ├── bootstrap-instructions-workspace.md # source for any AI tool (workspace mode)
│   ├── project-overview.md.template
│   ├── project-context.md.template
│   └── workflow.md.template
└── agents/                            # ← The four layers
    ├── roles/{category}/              # 🟢 add new roles here
    ├── capabilities/{category}/       # 🟢 add new capabilities here
    ├── personalities/{theme}/         # 🟢 add new themes here
    └── workflows/{category}/          # 🟢 add new generic workflows here
```

The whole tree, with what each directory holds, is in [docs/repository-layout.md](docs/repository-layout.md).

## 🛠️ Local development setup

### Prerequisites

- Git (for cloning your fork)
- Python 3.11 or later, to run the `cortex` command and `cortex-core` from your checkout
- Nothing else: a host project needs neither Bash nor Python, only the `cortex` binary

### Clone & test loop

A throwaway host project reads the spec **from your checkout**, not from a release: `cortex init --from` writes its bootstrap file from your templates, and points its `spec` at your checkout — every edit you make is read at once, nothing to re-sync.

```bash
# 1. Fork & clone your fork locally, and put the command on your PATH from it
git clone <your-fork-url> cortex-dev
cd cortex-dev
pip install -e core -e cli             # a `cortex` command running this checkout's code
cortex --version                       # cortex X.Y.Z-dev: the version this branch prepares

# 2A. A throwaway single project
mkdir /tmp/cortex-test-single && cd /tmp/cortex-test-single
cortex init --tool claude --from ~/cortex-dev          # or copilot/cursor/agents

# 2B. A throwaway workspace — services, and the team tier when agents/ is its own repository
mkdir /tmp/cortex-test-workspace && cd /tmp/cortex-test-workspace
cortex init --tool claude --workspace --service api --service core/web --from ~/cortex-dev

# 3. Check that the bootstrap file was generated correctly
cat CLAUDE.md   # (or .github/copilot-instructions.md, etc.)

# 4. Iterate: edit your checkout — roles, capabilities, workflows are read in place.
#    A change to templates/ reaches a project when you run cortex init --force --from again.
```

`cortex sync --from ~/cortex-dev` points an existing project at your checkout the same way; a plain `cortex sync` puts it back on the version its `cortex.toml` pins. Each run with `--from` warns that no version is checked — it is a checkout, not a release.

**Why test both modes?** Because single project and workspace exercise different paths of `cortex init` — services, their `@alias`, the team tier. The repository's CI runs both, on Linux and on Windows, through the install script and the built binary.

### Validation tools

```bash
cortex validate --strict                    # in a host project: overlay file integrity
cortex validate --strict                    # in this repository: the base as its own project (ADR-007 §3.1)
bash bin/check-english.sh                   # in this repository: tracked content is English (CI gate)
(cd core && python3 -m unittest discover -s tests)
(cd cli && python3 -m unittest discover -s tests)
```

If you change a base file under `agents/`, run `cortex validate` against a host project that uses overlays — your rename may break their `Base:` headers.

## 📥 What contributions are welcome?

| Type | Example | Difficulty |
|---|---|---|
| 🐛 Bug fix | A typo in `install.sh`, broken doc link | Easy |
| 📝 Docs improvement | Clearer wording, missing example | Easy |
| ➕ New capability | `cortex/agents/capabilities/databases/redis.md` | Medium |
| ➕ New role | `cortex/agents/roles/data/data-engineer.md` | Medium |
| ➕ New theme | `cortex/agents/personalities/star-wars/` | Medium |
| ➕ New workflow | `cortex/agents/workflows/ops/incident-response.md` | Medium |
| 🏗️ Architecture change | New cascade level, new layer, new merge semantic | Hard — needs ADR |

**Architecture changes** require an [ADR](docs/adr/) before code. See §"Architecture changes" below.

## ➕ How to add a new...

### ...role

1. Pick the right category: `engineering/`, `product/`, `security-compliance/`, `data/`, `communication/` — or propose a new one in your PR
2. Copy an existing role as a starting point (e.g. [agents/roles/engineering/lead-backend.md](agents/roles/engineering/lead-backend.md))
3. Fill in: SYSTEM PROMPT, profile, mission, responsibilities, principles, anti-patterns, naming conventions, capabilities section, interactions
4. If a personality theme exists in the project, add a corresponding character to `agents/personalities/{theme}/characters.md` and an individual card

**Quality bar:** every role must have at minimum:
- A clear SYSTEM PROMPT comment block stating mandatory behaviors
- A list of anti-patterns (what *not* to do)
- A `🔌 Capabilities` section telling the PM which capabilities to load

### ...capability

1. Pick the right category: `languages/`, `frameworks/`, `databases/`, `infrastructure/`, `security/` — or propose a new one
2. Copy an existing capability (e.g. [agents/capabilities/languages/php.md](agents/capabilities/languages/php.md))
3. Focus on **best practices and conventions** — not tutorials. Capabilities are loaded *on top of* a role; they should sharpen, not bloat.
4. Reference the capability in the relevant role(s) `🔌 Capabilities` section

**Quality bar:** capabilities should be **stack-agnostic at the project level** — they describe the technology, not your project's flavor of it. Project flavor goes in overlays.

### ...workflow

1. Use [templates/workflow.md.template](templates/workflow.md.template) as the starting structure
2. Place it in the appropriate category folder under `agents/workflows/`
3. Define triggers (when does the PM activate it?), agents involved, steps with checklists, and a "Definition of done"
4. Update [agents/workflows/README.md](agents/workflows/README.md) to list the new workflow

### ...personality theme

See the dedicated [docs/creating-a-theme.md](docs/creating-a-theme.md) — it walks through the full process including character cards.

### ...overlay (in a host project, not in cortex)

See [docs/extending-layers.md](docs/extending-layers.md). Overlays don't go in cortex itself — they live in the host project.

## 🏗️ Architecture changes — the ADR process

If your change affects the framework's structure, contracts, or core behavior (new cascade level, new merge semantic, breaking rename, new layer…), you must:

1. **Open an issue first** describing the problem and the alternatives you've considered
2. **Write an ADR** in `docs/adr/` following the [convention](docs/adr/README.md), its `Size` section first: the size sets how many review passes the record gets, and going past that budget, or splitting the record, is the decision of the contributor who carries it — a person, never an agent ([the process](docs/process/adr-implementation.md#10-size-and-review-budget))
3. **Submit the ADR PR separately** from the code PR — discussion happens in the ADR review
4. **Once the ADR is `Accepted`**, open the implementation PR linking back to the ADR

Why? Because changes to the framework affect every host project. The ADR is a forcing function for thoughtful discussion.

## 🎨 Style & conventions

### Markdown

- **Headings:** sentence case in body (`## Adding a role`), Title Case acceptable in cards (`## 🎯 Mission`)
- **Emoji:** allowed and encouraged in headings to aid scanning. Don't overdo it in body text.
- **Code blocks:** always specify the language for fenced blocks (` ```bash `, ` ```markdown `)
- **Links:** prefer relative (`[here](docs/getting-started.md)`) over absolute URLs
- **Tables:** use them for comparisons and references; avoid for narrative content

### Shell

- **`install.sh` is POSIX `sh`, not Bash** — `curl … | sh` runs it under dash on Debian and Ubuntu. No `[[ ]]`, no arrays, no `local`; everything runs from `main`, called on its last line, so that a download cut short runs nothing. Lint it with `shellcheck --shell=sh`.
- **`bin/*.sh`** — the repository's own tooling — is Bash: `set -eo pipefail` at top, `[[ ... ]]` for conditionals, colours through the existing `${GREEN}` / `${RED}` / `${BLUE}` / `${YELLOW}` / `${NC}` variables.
- Quote every variable expansion (`"$VAR"`, not `$VAR`), and run a script for real before committing — `sh -n` / `bash -n` only check its syntax.

### File naming

| Kind | Convention | Example |
|---|---|---|
| Role | `kebab-case.md` | `lead-backend.md` |
| Capability | `kebab-case.md` | `symfony.md` |
| Theme folder | `kebab-case` | `h2g2`, `star-wars` |
| Character card | `Character-Name.md` (PascalCase, hyphens for multi-word) | `Slartibartfast.md`, `Frankie-Benjy.md` |
| Workflow | `kebab-case.md` | `feature-development.md` |
| ADR | `ADR-{NNN}-{kebab-case}.md` | `ADR-001-layered-overrides.md` |
| Template | `name.md.template` | `workflow.md.template` |

## 🔀 Branch & PR workflow

1. **Branch from `main`** — or from an older major's branch, `N.x`, for a fix there — with a descriptive name: `feat/redis-capability`, `fix/init-workspace-template`, `docs/extending-layers-examples`
2. **Make atomic commits** — one logical change per commit. Cortex uses **[Conventional Commits](https://www.conventionalcommits.org/) prefixed with a [gitmoji](https://gitmoji.dev/)** (see table below).
3. **Update the changelog** if your change is user-visible: add an entry under `## [Unreleased]` in [`CHANGELOG.md`](CHANGELOG.md), in its Keep a Changelog group (`Added`, `Changed`, `Fixed`, …)
4. **Run validators** before pushing
5. **Open the PR** with:
   - A clear description of *why* (not just *what*)
   - A "Test plan" checklist (how you verified it works)
   - What [automation or AI agent](#automation-and-ai-agents) took part, or `none`
   - For architecture changes, link the ADR PR
6. **Address review feedback** with new commits. Every pull request is merged with a **merge commit** — the repository allows nothing else: a squash or a rebase rewrites the commits a stacked branch is built on, and drops from `main` the commits a pre-release is tagged on

> **Delivering a multi-phase ADR?** The branches, the stacked pull requests, the issue hierarchy and the gates are described in [docs/process/adr-implementation.md](docs/process/adr-implementation.md).

### Automation and AI agents

Using an AI tool, an agent or a bot is fine. **Say so in the pull request description**: when one wrote any part of the pull request — code, tests, documentation, the description itself — or opened it, name it and say what it did, under *Automation*. When none did, write `none` there. The reviewer then reads the change knowing how it was made.

The description is the place for it: a commit takes no `Co-Authored-By:` trailer ([commit message convention](#commit-message-convention)).

### A first change, step by step

From the clone to the pull request, for a fix or a small feature:

1. **Fork the repository and clone your fork**: `git clone <your-fork-url> cortex-dev && cd cortex-dev`.
2. **Check out what you change.** `main` holds the newest major version. A fix for an older major starts from its line's branch — `git switch 1.x` once 2.0.0 has shipped ([ADR-009 §3.11](docs/adr/ADR-009-release-cycle.md#311-lines--several-major-versions-at-once)). To reproduce a bug in a release first, check out its tag: `git switch --detach 1.7.0`, then back to the branch you will change.
3. **Branch** from it: `git switch -c fix/init-workspace-template`.
4. **Make the change, and its entry** under `## [Unreleased]` in [`CHANGELOG.md`](CHANGELOG.md), in its group — `Fixed`, `Added`, `Changed`, `Removed`… A breaking change starts its entry with 💥, or sits under a heading marked so, `### 💥 Breaking`.
5. **Run the command from your checkout**: `pip install -e core -e cli`, then `cortex --version`. It prints `cortex X.Y.Z-dev`, the version your branch prepares, which `CHANGELOG.md` gives ([ADR-009 §9](docs/adr/ADR-009-release-cycle.md#9-amendments)): the highest release it names, bumped by the `[Unreleased]` entries — a patch for fixes only, a minor for an addition, a change or a deprecation, a major for a removal or an entry marked 💥. After 1.7.0, a fix prepares `1.7.1-dev`, an addition `1.8.0-dev`. Your checkout serves a project pinned to a release before it, and is too old for one pinned to the release it prepares. `cortex upgrade` moves no project to it unless you name it: `cortex upgrade 1.8.0-dev`, in a throwaway project — never in a committed `cortex.toml`, nor in the team's file, which your teammates read; `--local 1.8.0-dev` tries it in a project of yours. `cortex init` pins it in a new project, and warns: no teammate can download it — nothing a run writes for it is said to commit, and `--branch` and `--commit` make no branch and no commit for it.
6. **Test**: the suites — `(cd cli && python3 -m unittest discover -s tests)`, and `core/`'s when you touched it — then [a throwaway project](#clone--test-loop), and [the checklist](#-testing-checklist-before-opening-a-pr).
7. **Open the pull request** against the branch you started from, `main` or `N.x`, with the *why*, a test plan and [what automation took part](#automation-and-ai-agents). Its CI runs the tests, and the `binary` workflow builds the `cortex` binary of each target at `X.Y.Z-dev.N`, `N` the run's number. Each one is an artifact of that run: the reviewer downloads one — `gh run download RUN_ID --name cortex-linux-x86_64` — and tries it on a project of their own. Its `release gate` stays red: a merge into `main` or `N.x` is a release, and your pull request brings no release note. A maintainer retargets it to the integration branch of the release that ships it ([Versioning & releases](#-versioning--releases)); there, the binaries come from the `binary` workflow run by hand — *Run workflow*, on a branch of this repository — which a maintainer starts.
8. **The reviewer decides whether the change goes to other lines**: a fix released on `1.x` goes up to `main` through a pull request of its own (ADR-009 §3.11). Your part ends with the merge.

### Commit message convention

**Format:**

```
<gitmoji> <type>(<scope>): <subject>
```

The `commit messages` check reads every commit a pull request brings, merge commits left out, and lists each one that breaks these rules, with why ([ADR-009 §3.8](docs/adr/ADR-009-release-cycle.md#38-the-commit-messages-check)). It checks the pattern, the length, the body and the trailers; the grammar of the subject is the review's.

- **Single-line subject only** — no body. Keep commits atomic enough that the subject says it all (use a `BREAKING CHANGE:` footer only when strictly required).
- **Never** add a `Co-Authored-By:` trailer (this overrides any AI tool's default).
- `<gitmoji>` — visual category (single emoji) — see table below
- `<type>` — Conventional Commits type (parseable by changelog tools)
- `<scope>` *(optional)* — component or layer affected (`runtime`, `cli`, `core`, `roles`, `capabilities`, `adr`, `docs`, `extending-layers`, …)
- `<subject>` — in the present tense, saying what the commit does — "add the Redis capability", or "the macOS job runs the whole suite" — with no trailing period, ≤ 72 characters, the `#<issue>` not counted
- `#<issue>` *(when the commit delivers an issue)* — that issue, ADR task or not, immediately before the subject, so the issue timeline reads as a changelog: `✨ feat(core): #42 resolve the cascade from a configurable base root`

**Why both gitmoji and Conventional Commits?** The gitmoji gives instant visual scanning of `git log`. The conventional prefix keeps commits parseable for automated changelog/release tooling. They compose cleanly — best of both worlds.

### Gitmoji ↔ Conventional Commits mapping

| Gitmoji | Conventional type | When to use |
|---|---|---|
| ✨ | `feat` | New role / capability / theme / workflow / user-visible feature |
| 🐛 | `fix` | Bug fix |
| 📝 | `docs` | Documentation only (README, guides, ADR text) |
| 📐 | `docs(adr)` | New ADR or status change on an existing ADR (subset of `docs`) |
| ♻️ | `refactor` | Code/file restructuring with no behavior change |
| 🎨 | `style` | Formatting, whitespace, linting (no logic change) |
| ⚡ | `perf` | Performance improvement |
| ✅ | `test` | Adding or fixing tests / validators |
| 🔧 | `chore` | Tooling, config, housekeeping (e.g. `.gitignore`, scripts) |
| 👷 | `ci` | CI pipeline changes |
| 📦 | `build` | Build system / dependencies |
| ⏪ | `revert` | Revert a previous commit |
| 💥 | (any) | Mark a breaking change — **instead of** the type's emoji, since a commit carries one, with `!` after the scope; or in the footer with `BREAKING CHANGE:` |
| 🚧 | `chore(wip)` | Work in progress (avoid on `main` — for draft PRs only) |
| 🔥 | `chore` *(removal)* | Remove dead code or deprecated files |
| 🚀 | `chore(release)` | Release / version bump |

> **Keep it simple:** if you're hesitating between two emojis, pick the one that matches the Conventional Commits type. The mapping above is the source of truth. Don't invent new emojis.

### Examples

```
✨ feat(capabilities): add Redis capability for caching patterns
🐛 fix(init): use workspace template when --workspace flag is set
📝 docs(extending-layers): add example for personality character overlay
📐 docs(adr): mark ADR-001 as Accepted
♻️ refactor(init): replace hardcoded heredoc with template loader
✅ test(validate): cover non-overridable characters.md case
🔧 chore: rename copilot-instructions templates to bootstrap-instructions
💥 feat(roles)!: rename lead-backend → senior-backend

BREAKING CHANGE: host projects must update overlay headers
that reference cortex/agents/roles/engineering/lead-backend.md
to point to senior-backend.md instead.
```

> Note the `!` after the scope on the breaking change — it's the Conventional Commits marker, complementing the 💥 emoji.

## 📦 Versioning & releases

Cortex follows **semantic versioning** with a pragmatic interpretation:

| Bump | Trigger |
|---|---|
| **Major** (1.0.0) | Breaking change to the layer cascade contract, role schema, the `cortex` command line, or `cortex.toml` |
| **Minor** (0.x.0) | New role/capability/theme/workflow; new ADR-anchored feature |
| **Patch** (0.x.y) | Bug fix, docs improvement, internal refactor |

**What a later `cortex` promises within a major version** (ADR-008 §9): it accepts what an earlier one accepted. A check it adds to `cortex validate` reports a warning, never an error, until the next major version. `--strict` fails on warnings, so a CI that runs it installs the binary of the version `cortex.toml` pins — [the migration guide](docs/migrating-to-the-binary.md#5-ci) has the lines — and a bump of `version` is the change that brings the new checks.

Release process (maintainers only). A release is a **stack of pull requests onto an integration branch**, not a series of pushes to `main`:

1. Cut the integration branch from `main` and push it: `release/{version}`, or `release/adr-NNN-slug` when the release delivers the stack of an ADR — see [the branch model](docs/process/adr-implementation.md#1-branch-model). It gets no pull request of its own until the end
2. The first pull request's description sizes the release and gives its review budget ([§10](docs/process/adr-implementation.md#10-size-and-review-budget)) — a release carrying an ADR takes the record's. Feature pull requests target the integration branch; one that builds on another is stacked on it, and a contributor's pull request opened against `main` is retargeted. Each adds its entry under `## [Unreleased]` in [`CHANGELOG.md`](CHANGELOG.md)
3. The release artefacts come **last**, in a pull request stacked on top of everything else: `changelog/{version}.md`, the detailed, narrated release note, and the `{version}` section of `CHANGELOG.md` (Keep a Changelog) that replaces the `[Unreleased]` entries and links to that note. Last, because they rewrite the `[Unreleased]` anchor every feature pull request also touches. The heading is written **final** — its release date and `_(Released)_` — because `CHANGELOG.md` is never edited after a release: if the final pull request slips to another day, the date is corrected by a commit on the integration branch, which the final pull request carries — the gate refuses any other day — and so is the ADR's implemented date, in its header and in the ADR index, when the release ships one. `CHANGELOG.md` is the single source of truth for versions; **no version number lives anywhere else** (README, docs, …) to avoid stale copies
4. Merge the stack in order — with a **merge commit**, the only method the repository allows, see [the stacking rules](docs/process/adr-implementation.md#2-stacking-the-phases) — **into the integration branch, never around it into `main`**. The pull requests of a stack run the tests from source; the `binary` workflow, which builds what ships, runs on the push to that branch. Once the stack is merged, start `core tests`, `cli tests` and `memory tests` by hand on it: its pull requests run no macOS job, and its pushes may cancel one another
5. **A release that changes the pipeline publishes a release candidate first** — `binary.yml`, the `release*` workflows, the actions under `.github/actions/`, `cli/build.py` or the install scripts ([ADR-009 §3.7](docs/adr/ADR-009-release-cycle.md#37-pre-releases)). *Run workflow* on the `release` workflow, from the integration branch, with `X.Y.Z-rc.1`: it leaves a draft pre-release, which you publish. Any release may cut pre-releases the same way — `X.Y.Z-alpha.N`, `X.Y.Z-beta.N`, `X.Y.Z-rc.N`, in that order; they are versions, never `latest`, and each one stays
6. Once `binary` is green on the integration branch, open its pull request into `main`. The `release gate` names the version it releases, or says why it may not merge: exactly one new release note, its section first and **dated the day it merges, in UTC**, a version higher than every release, no draft waiting ([§3.2](docs/adr/ADR-009-release-cycle.md#32-the-release-gate--what-may-merge-into-main)). A date gone stale overnight turns it red. Once every check is green, add it to the **merge queue**, which runs the checks again at the moment of merging and merges with a merge commit
7. **The merge is the release.** The `release` workflow builds it — the four targets, the glibc floor, the spec archive, `SHA256SUMS`, an attestation for each — and about a quarter of an hour later the draft `{version}` is on the Releases page, with its seven assets and the note as its body. Read it, then press **Publish release**: GitHub creates the tag on the merged commit, the release is immutable, and the `release guard` checks it — the assets, their provenance, the signature of `SHA256SUMS`, `latest`. **Nobody pushes a version tag**: a tag pushed by hand starts nothing. **Nothing is made with *Draft a new release***: a release without its assets cannot get them, and its version is spent. Check that the assets are there before announcing the release — the install scripts install from them. Wait for one release's draft before merging the next release: the gate sees drafts, not a release still being built ([§9](docs/adr/ADR-009-release-cycle.md#9-amendments))

**An older major version** lives on its own branch, `N.x`, cut from its last release when the next major ships: the same steps, with `N.x` for `main`, and its releases are never `latest`. A fix released there reaches `main` through a pull request from `N.x` that adds `main`'s own release note ([§3.11](docs/adr/ADR-009-release-cycle.md#311-lines--several-major-versions-at-once)). After cutting a line, run `bin/setup-release.sh xod-labs/cortex` again: it gives the line its merge queue, and reports the line's classic branch protection if it requires checks: one written for a pattern, such as `*.x`, reaches a line only once it is cut.

**The repository's settings** — the ruleset, the merge queue, immutable releases — are applied by `bin/setup-release.sh` and checked by its `--check` ([§3.10](docs/adr/ADR-009-release-cycle.md#310-the-repositorys-settings--binsetup-releasesh)). If the cycle itself cannot run and the change that fixes it cannot merge, §3.10 has the procedure: an issue, the ruleset disabled — never deleted, never bypassed — the one change, and the script run again.

### Release names

Every release carries a **name** — a short phrase that says what the release is about, never a generic label: `Marginalia` for the comment-discipline release, `Trapdoor` for the security traps, `Reuse before create` for a patch. It appears in exactly two places:

- the `CHANGELOG.md` heading — `## [0.9.0] - 2026-09-23 — Beware of the Leopard _(Released)_`
- the release note's title — `# 🚀 Cortex v0.9.0 — Beware of the Leopard`

The note then opens with an **epigraph**: a short quote that makes the release's point better than its summary, attributed to whoever says it — so far always someone from *The Hitchhiker's Guide to the Galaxy*. A patch gets its own name, like any other release. The name and the `v` belong to the note's title only: the tag and the GitHub Release carry the bare version (`0.9.0`). Every release since 0.1.0 has followed this; it is written down here so it outlives the memory of whoever started it.

## 🧪 Testing checklist before opening a PR

- [ ] Markdown lints cleanly (no broken links, no malformed tables)
- [ ] If you touched `cli/` or `templates/`: `cli/tests` passes — it replays `cortex init` across its parity matrix, and a deliberate change to what it writes is re-captured and reviewed (`cli/tests/init_matrix.py`)
- [ ] If you added overlays in `templates/` or examples: ran `cortex validate` in a host project
- [ ] If you added a role/capability: tested it against a host project with a sample prompt
- [ ] Changelog entry added (if user-visible)
- [ ] PR description includes the test plan
- [ ] PR description says what [automation or AI agent](#automation-and-ai-agents) took part, or `none`

## 🆘 Getting help

- Questions about Cortex itself → open a GitHub Discussion or issue
- Questions about your host project's overlays → that's a project concern, not a Cortex concern
- Architecture proposals → start with an issue, then propose an ADR

## 🪪 License

Cortex is released under the license stated in the repository root. By contributing, you agree your contribution is licensed under the same terms.

---

> *"The greatest literary works are those that tell people what they already know."* — Oolon Colluphid
>
> Good documentation is the same. Thank you for keeping this project readable.

⭐ If Cortex is useful to you, a star helps other people find it. It is for people only: GitHub forbids automated starring, so please don't have a bot do it. It has no effect on how a pull request is reviewed.
