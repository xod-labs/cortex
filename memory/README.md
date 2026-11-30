# xodlabs-cortex-memory

The memory engine of [Cortex](https://github.com/xod-labs/cortex): it searches a project's spec, its
team's layers, its services and its docs by meaning. It ships as a command, `cortex-memory`, and as
an image for a team's server, `ghcr.io/xod-labs/cortex-memory`.

```bash
uvx --from xodlabs-cortex-memory cortex-memory index      # in a project
uvx --from xodlabs-cortex-memory cortex-memory search "who pins the version"
```

It runs a local service: one process holds the index and the model, and every command and IDE talks
to it. With `CORTEX_MEMORY_URL`, every command talks to a team's server instead.

Documentation: [docs/memory](https://github.com/xod-labs/cortex/tree/main/docs/memory). Design:
[ADR-016](https://github.com/xod-labs/cortex/blob/main/docs/adr/ADR-016-memory-engine.md).
Licence: Apache 2.0.
