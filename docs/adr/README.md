# Architecture Decision Records

> *"Fjords take millions of years. A good architecture deserves at least an hour of thought — and a written trace."* — Slartibartfast

This folder gathers the **Architecture Decision Records** (ADRs) of the Cortex framework itself.

An ADR documents a **significant architectural decision**: the context that triggered it, the alternatives considered, the chosen option, and its consequences. ADRs are **append-only** — they freeze the reasoning of a moment in time.

## Why ADRs?

- **Memory** — Future contributors (humans or AI) understand *why* a decision was made, not just *what* was decided.
- **Reversibility lens** — The "Consequences" section forces us to face the cost of the decision, not just its benefits.
- **Onboarding** — Reading ADRs in order is the fastest path to understanding the framework's design philosophy.

## Conventions

| Aspect | Rule |
|---|---|
| **Filename** | `ADR-{NNN}-{kebab-case-title}.md` (e.g. `ADR-001-layered-overrides.md`) |
| **Numbering** | Strict sequential, never reused — even for superseded ADRs. A planned record holds no number: its epic is titled `ADR · …`, and the record takes the next free number the day its text is written (since 2026-11-04) |
| **Status** | One of: `Proposed`, `Accepted`, `Implemented`, `Deprecated`, `Superseded by ADR-XXX` — `Implemented` applies to a phased ADR once every phase has merged |
| **Modification policy** | Append-only. What was decided is never rewritten. To **replace** a decision, write a new ADR that supersedes the old one, and mark the old one `Superseded by ADR-XXX` — the only metadata change allowed. To **adjust** it — a contract refined during implementation, a consequence found later — append a dated entry to the ADR's own `Amendments` section, the last one, saying what changed and why, and pointing at the issues that carry it. A section-sized adjustment does not warrant a new ADR; a changed decision does. See [docs/process/adr-implementation.md §9](../process/adr-implementation.md#9-closing-an-adr), item 2. |
| **Scope** | Decisions that affect Cortex's structure, contracts, or behavior. Not implementation details. |

## Required sections

Every ADR must contain:

1. **Status** + date
2. **Size** — from ADR-014 on, right after the header and before §1: the five criteria of
   [docs/process/adr-implementation.md §10.1](../process/adr-implementation.md#101-the-size), each
   scored with one line of why, the total, the size and its review budget. An L record says
   whether it can be split. At closing, the same section gets what was spent
   ([§10.5](../process/adr-implementation.md#105-what-was-spent-at-closing)):

   ```markdown
   ## Size

   | Criterion | Score | Why |
   |---|---|---|
   | Phases | M (2) | four phases |
   | Public surface | L (3) | `cortex config`, `--team`, `--local`, three keys |
   | User files Cortex writes | L (3) | the team's file and its lock, the bootstrap's format |
   | Environment matrix | L (3) | git or none, links, both workspace flavours, Windows |
   | Existing ADRs touched | M (2) | ADR-008, ADR-010 |

   **13 — L.** Budget: 4 review passes, 2 counter-review rounds each. Split: …
   ```
3. **Context** — What situation triggers the decision?
4. **Decision** — What is decided, in clear terms?
5. **Detailed contract** — How exactly does it work? (schemas, examples, edge cases)
6. **Consequences** — Positive, negative, neutral impacts
7. **Alternatives considered** — What was rejected and why
8. **References** — Linked files, related ADRs, external sources

An ADR delivered in several steps adds:

9. **Phases** — numbered, each with its scope and its acceptance criteria. This list is the
   authoritative scope: the implementation issues quote it rather than paraphrase it, and the
   phase numbers become the `phase:N` labels. How a phased ADR is then delivered — branches,
   issues, gates — is described in [docs/process/adr-implementation.md](../process/adr-implementation.md).

## Index

| ADR | Title | Status | Date |
|---|---|---|---|
| [ADR-001](ADR-001-layered-overrides.md) | Layered overrides — cascade resolution for all agent layers | Accepted | 2026-04-28 |
| [ADR-002](ADR-002-cortex-runtime.md) | Cortex Runtime — deployable engine + runtime project binding | Accepted | 2026-06-02 |
| [ADR-003](ADR-003-persistence-state-layer.md) | Persistence & operational state layer | Accepted | 2026-06-03 |
| [ADR-004](ADR-004-api-security.md) | API security & trust model | Accepted | 2026-06-03 |
| [ADR-005](ADR-005-execution-model-resilience.md) | Execution model & resilience | Accepted | 2026-06-03 |
| [ADR-006](ADR-006-workspace-shareable-repo.md) | Team context in `agents/`, developer context at the workspace root | Accepted | 2026-07-20 |
| [ADR-007](ADR-007-cortex-core.md) | Cortex Core — unified cascade resolution | Implemented | 2026-09-27 |
| [ADR-008](ADR-008-cortex-binary.md) | The `cortex` binary — one-line install, one store per machine, `cortex.toml` per project | Implemented | 2026-09-30 |
| [ADR-009](ADR-009-release-cycle.md) | The release cycle — every merge into `main` is a release, drafted by CI, published from GitHub | Implemented | 2026-10-31 |
| [ADR-010](ADR-010-lock-and-upgrade.md) | `cortex.lock`, `cortex upgrade` and the bootstrap marker | Implemented | 2026-11-04 |
| [ADR-011](ADR-011-project-registry.md) | The project registry — a machine's Cortex projects, for the CLI and the cockpit | Implemented | 2026-11-05 |
| [ADR-012](ADR-012-bootstrap-block.md) | The bootstrap file: Cortex's block, then the team's | Implemented | 2026-11-06 |
| [ADR-013](ADR-013-configuration-cascade.md) | The configuration cascade — the team's settings, the machine's, and where each value comes from | Implemented | 2026-11-12 |
| [ADR-014](ADR-014-ide-modes.md) | The IDE modes — a bootstrap rendered from the resolution, and access to the store for each tool | Implemented | 2026-11-20 |
| [ADR-015](ADR-015-release-origin.md) | Where a release comes from — a signed `SHA256SUMS`, checked by `cortex self-update` | Implemented | 2026-11-28 |
| [ADR-016](ADR-016-memory-engine.md) | The memory engine — a `VectorStore`, an `Embedder`, and the `cortex-memory` component that runs them | Implemented | 2026-12-28 |
| [ADR-017](ADR-017-memory-entry.md) | The memory entry — `cortex mcp`, `cortex search`, and where a search goes | Accepted | 2026-12-30 |

## Authoring an ADR

1. Copy the latest ADR as a starting structure
2. Increment the number
3. Fill in its `Size` section first: the size sets the review budget, and a cap reached or a split is the call of the contributor who carries it — a person, never an agent ([§10](../process/adr-implementation.md#10-size-and-review-budget))
4. Open a PR — the discussion happens in the PR review, not in the ADR text
5. Once accepted, change `Status: Proposed` → `Status: Accepted` + commit
6. Update the index above
