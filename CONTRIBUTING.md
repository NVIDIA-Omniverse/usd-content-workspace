<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Contributing

This project is currently not accepting external contributions.

## Where changes go

Each service, API and library in this repository is developed in its own source project. Released versions arrive here as squashed snapshots that replace the component's directory. To change a component, change it in its source project. An edit made directly under a component directory will be overwritten by the next snapshot.

Changes that belong in this repository directly:

- Repository governance: the root `README.md`, `CHANGELOG.md`, `AGENTS.md`, `CLAUDE.md`, `llms.txt`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md` and `SECURITY.md`.
- The documentation under `docs/` and the agent skills under `skills/`.
- Area index pages: `<area>/README.md`, `examples/README.md`, `storage/skills/`, and the `api/` and `conformance/` indexes that point into an implementation's workspace (for permissions, thumbnails, user identity, storage conformance, and metadata conformance).
- Repo-layout adaptations needed for components to build in this layout. Record them in `SOURCE_VERSIONS.md`.

## Service version updates

Include both version tables in the same commit as a service version change. After copying a snapshot, run the following from the repository root with Python 3.11 or newer. Use the same commands in any process that prepares snapshot commits.

```sh
python3.11 .github/scripts/service_versions.py --write
python3.11 .github/scripts/service_versions.py
git add docs/overview/service_versions.md skills/usd-content-workspace-expert/references/versions-source-snapshot.md
```

The generator updates only the marked tables in the [docs](docs/overview/service_versions.md) and [workspace skill](skills/usd-content-workspace-expert/references/versions-source-snapshot.md). Review the diff and check related build, configuration and API guidance. A source change that leaves the version unchanged needs no table edit. Register new services in [the generator](.github/scripts/service_versions.py) and point to their version declarations. Resolve missing or ambiguous identifiers in the source project.

For automatic updates on local commits, enable the tracked hook with `git config --local core.hooksPath .githooks` if the checkout has no custom hooks. Otherwise invoke `.githooks/pre-commit` from your existing hook. It reads staged inputs and stages changed tables. It stops before overwriting unstaged edits to either affected page. CI checks the committed tables independently of local hook settings.

## Pull requests

- Maintainers: if this checkout contains `docs/plc/MAINTAINING.md`, follow it for lifecycle metadata, CI and review routing.

## Licensing

Components keep their own licenses. Check the LICENSE file in the component's directory before copying code between components. New files at the repository root carry SPDX headers.
