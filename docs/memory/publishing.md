# Publishing the memory engine

What a release publishes for the memory engine, and the steps outside the repository that a
maintainer takes once, before the first publication. The rules are in
[ADR-016](../adr/ADR-016-memory-engine.md) §3.10.

## What a release does

| When | What |
|---|---|
| A pull request into `main` or a line | The release gate refuses it when a distribution's files changed since the previous release of the line while its version is one PyPI already holds (`.github/actions/distributions/`). |
| A candidate's run (`release.yml`) | The same check, on the `release/**` branch, before any draft. |
| A release is published | `memory-publish.yml` waits for the release guard's run on the tag, then publishes to PyPI each version PyPI lacks. It compares a version PyPI already holds by its `RECORD`, and pushes the image when the component's or the core's version moved. |
| A pre-release is published | The same, on TestPyPI: each moved distribution is published as `X.Y.Z.dev<run>`, and the image under the candidate's tag only. |

Wheels and the image are attested, and never attached to the release. A failed publication burns
nothing: run the workflow again on the same tag, and it skips what is already there.

## Before the first publication

These steps are taken in the services' settings, never in the repository. Each is a maintainer's
step:

1. **Reserve `xodlabs-cortex-memory` on PyPI.** Publish a placeholder, the way `pypi.yml` did for
   the core in #86: run that workflow with the component's name, or copy it for that name.
2. **Reserve both names on TestPyPI too**: `xodlabs-cortex-core` and `xodlabs-cortex-memory`.
3. **Add a trusted publisher for each distribution, on PyPI and on TestPyPI.** It names:
   - the repository: `xod-labs/cortex`;
   - the workflow: `memory-publish.yml`;
   - the environment: `pypi`.
4. **Let the `pypi` environment's deployment policy admit the release tags.** Today it admits
   `main` alone.
5. **After the image's first push, make its package on the GitHub Container Registry
   (`ghcr.io/xod-labs/cortex-memory`) public**, and link it to this repository.

Until step 4 is done, the publication's `publish` job fails at the environment's gate. Nothing else
is affected: run the workflow again on the tag once the policy admits it.
