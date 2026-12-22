<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Source and releases

The usd-content-workspace repository publishes the Omniverse Storage APIs components listed in the [component map](components.md). Each component is developed in its own source project. Released source arrives here as snapshot pull requests that apply the source project's export rules and replace the component's destination directory. Component changes therefore belong in the source project; an edit made under a component directory is overwritten by the next snapshot.

| Term | Meaning on this page |
| --- | --- |
| Component | One service, API or library directory, for example `storage/reference/storage-service`. The [component map](components.md) lists them. |
| Source project | The project where a component is developed. Changes to the component start there. |
| Snapshot | A squashed copy of one component at one source commit. It replaces the component's whole destination directory. |
| Export rules | The source project's publish job at the source commit: its ignore file, usually `.publishignore`, and its prepare and verify scripts. They decide which files a snapshot contains. |
| Layout adaptation | A file edited in this repository after its snapshot so that the component builds in this layout. |
| Repository tag | A Git tag on this repository. It marks one commit, and so one snapshot of every component at once. |
| Import refresh | A maintainer commit that regenerates `SOURCE_VERSIONS.md` and `SOURCE_MANIFEST.json` from the snapshot pull requests in this repository's history. Snapshot pull requests do not update these files themselves. |

Maintained directly in this repository:

- the root [README.md](../../README.md), [CHANGELOG.md](../../CHANGELOG.md), [AGENTS.md](../../AGENTS.md), [CLAUDE.md](../../CLAUDE.md), [llms.txt](../../llms.txt), [CONTRIBUTING.md](../../CONTRIBUTING.md), [CODE_OF_CONDUCT.md](../../CODE_OF_CONDUCT.md) and [SECURITY.md](../../SECURITY.md);
- this documentation (`docs/`) and the `skills/` directory;
- the area index pages (`<area>/README.md`, and the `api/` and `conformance/` indexes that point into an implementation's workspace);
- repo-layout adaptations needed for components to build in this layout, recorded in [SOURCE_VERSIONS.md](../../SOURCE_VERSIONS.md).

See [Where changes go in CONTRIBUTING.md](../../CONTRIBUTING.md#where-changes-go) for the full rules.

## Versions

A repository tag fixes the snapshot of every component at that commit. The [service versions table](service_versions.md) lists the independent version each component declares. For requirements and changes, read the component changelogs, for example the [Storage Service](../../storage/reference/storage-service/CHANGELOG.md), [Metadata API](../../metadata/api/CHANGELOG.md), [User Info Service](../../user-identity/reference/microsoft-graph-userinfo-service/CHANGELOG.md), [Event Aggregation Service](../../notifications/reference/event-aggregation-service/CHANGELOG.md) and [Event Consumer Service](../../notifications/reference/event-consumer-service/CHANGELOG.md) changelogs. Snapshots can include prerelease or unreleased changes.

The last import refresh recorded component versions, tags and source commits in [SOURCE_VERSIONS.md](../../SOURCE_VERSIONS.md). These records can lag new service commits. Three files record where each snapshot came from:

| File | Contents | Structure |
| --- | --- | --- |
| [SOURCE_VERSIONS.md](../../SOURCE_VERSIONS.md) | One row per component directory, followed by the list of layout adaptations. | A Markdown table with the columns in [Source versions columns](#source-versions-columns), then notes and a `Layout adaptations` section listing the files edited here after their snapshot. |
| [SOURCE_MANIFEST.json](../../SOURCE_MANIFEST.json) | The SHA-256 checksum of every file in each component, and the original and current checksums of each layout adaptation. | A top-level `components` array with one object per component. The [source manifest fields](components.md#source-manifest-fields) table defines each field. |
| [IMPORT_STATUS.md](../../IMPORT_STATUS.md) | Where the components come from, their licensing, and which builds CI verifies. | Prose sections `Sources`, `Licensing and publish rules` and `Build verification`. |

### Source versions columns

| Column | Type | Always filled | Meaning |
| --- | --- | --- | --- |
| `Component` | Directory path | Yes | Component directory relative to the repository root, for example `common/observability`. |
| `Declared version` | Version string or `—` | Yes | Version declared by the component's package manifest or changelog, for example `0.14.0`. An em dash (`—`) means the component declares no version, as for `discovery/api`. |
| `Source tag` | Tag name or `untagged` | Yes | Source project tag of the snapshot, for example `1.3.1-rc.2`. `untagged` means the snapshot came from a branch commit rather than a release tag. |
| `Source commit` | 40-character commit ID | Yes | Full source project commit of the snapshot. |
