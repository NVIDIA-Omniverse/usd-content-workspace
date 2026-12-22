<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Repo layout

The [usd-content-workspace repository](https://github.com/NVIDIA-Omniverse/usd-content-workspace) groups code by capability. Each component directory leads to its API specifications, reference implementations and available conformance tests, the suites that check an implementation against its API specification. You can replace a reference implementation with one that connects to your own infrastructure.

## Component map

Select a component to browse its directory. A check mark means the linked resource is present in this checkout. An empty box means it is absent.

| Component | API specification | Conformance tests | Reference implementation |
| --- | --- | --- | --- |
| [Storage](../../storage/) | [☑ API](../../storage/api/) | [☑ Conformance](../../storage/conformance/) | [☑ Reference](../../storage/reference/) |
| [Metadata](../../metadata/) | [☑ API](../../metadata/api/) | [☐ No suite](../../metadata/conformance/) | [☑ Reference](../../storage/reference/storage-service/)<br>([Storage Service](../../storage/reference/storage-service/docs/helm/storage-metadata.rst)) |
| [Notifications](../../notifications/) | [☑ API](../../notifications/api/) | ☑ Conformance<br>([publish](../../notifications/reference/event-aggregation-service/conformance_tests/), [consumer](../../notifications/reference/event-consumer-service/conformance_tests/)) | [☑ Reference](../../notifications/reference/) |
| [Discovery](../../discovery/) | [☑ API](../../discovery/api/) | [☑ Conformance](../../discovery/reference/discovery-service/operator/conformance/) | [☑ Reference](../../discovery/reference/) |
| [User identity](../../user-identity/) | [☑ API](../../user-identity/api/) | [☑ Conformance](../../user-identity/conformance/) | [☑ Reference](../../user-identity/reference/) |
| [Permissions](../../permissions/) | [☑ API](../../permissions/api/) | [☑ Conformance](../../permissions/conformance/) | [☑ Reference](../../permissions/reference/) |
| [Thumbnails](../../thumbnails/) | [☑ API](../../thumbnails/api/) | [☑ Conformance](../../thumbnails/conformance/) | [☑ Reference](../../thumbnails/reference/) |

Most components use `api/`, `conformance/` and `reference/`. Some `api/` and `conformance/` directories hold only an index page that points to the files inside the reference implementation's directory. Notifications keeps tests with each service, and Discovery keeps them under the Auto Discovery operator.

## Reference implementations

| Component | Directories and capabilities |
| --- | --- |
| [Storage](../../storage/) | [storage-service/](../../storage/reference/storage-service/) reads and writes S3 and Azure objects.<br>[storage-core/](../../storage/reference/storage-core/) provides backend interfaces and request handlers.<br>[filesystem_example/](../../storage/api/filesystem_example/) serves local files and versions.<br>[externals/](../../storage/reference/externals/) contains the Azure SDK fork.<br>[skills/](../../storage/skills/) provides Storage guidance. |
| [Metadata](../../metadata/) | The [Storage Service](../../storage/reference/storage-service/) stores and retrieves key/value pairs in a configured database. |
| [Notifications](../../notifications/) | [event-aggregation-service/](../../notifications/reference/event-aggregation-service/) publishes events to RabbitMQ.<br>[event-consumer-service/](../../notifications/reference/event-consumer-service/) delivers matching events to subscribers.<br>[common/](../../notifications/reference/common/) provides shared messaging and authentication code. |
| [Discovery](../../discovery/) | [operator/](../../discovery/reference/discovery-service/operator/) queries services and builds a catalog.<br>[chart/](../../discovery/reference/discovery-service/chart/) serves a fixed list of endpoints. |
| [User identity](../../user-identity/) | [microsoft-graph-userinfo-service/](../../user-identity/reference/microsoft-graph-userinfo-service/) looks up users, groups and memberships through [Microsoft Graph](https://learn.microsoft.com/en-us/graph/use-the-api), the Microsoft API for Microsoft Entra ID directory data. |
| [Permissions](../../permissions/) | [envoy-auth-extension/](../../permissions/reference/envoy-auth-extension/) validates access tokens.<br>[permission-service/](../../permissions/reference/permission-service/) evaluates access policies.<br>[permission-ui/](../../permissions/reference/permission-ui/) lets administrators manage services and policies.<br>[storage-permission-ui/](../../permissions/reference/storage-permission-ui/) embeds file and folder access controls in an application. |
| [Thumbnails](../../thumbnails/) | [thumbnail-service/](../../thumbnails/reference/thumbnail-service/) manages preview associations and runs the worker that converts source files into previews. |

## Shared libraries

[common/](../../common/) contains libraries used by multiple services.

- [observability/](../../common/observability/) provides logging, tracing and metrics.
- [url-normalizer/](../../common/url-normalizer/) normalizes resource URLs so services can compare addresses consistently.

## Client examples

[examples/](../../examples/) shows how clients use a deployment.

- [navigator-ui/](../../examples/navigator-ui/) lets users browse folders, upload files and inspect metadata in a browser.
- [navigator-cli/](../../examples/navigator-cli/) provides the `sn` command for browsing and managing files from a terminal.

## Additional files

| Path | Contents |
| --- | --- |
| <a href="https://github.com/NVIDIA-Omniverse/usd-content-workspace/tree/main/skills" target="_blank" rel="noopener noreferrer">skills/</a> | [Ask a coding agent](../agents.md) to select services, explain configuration or diagnose a failed request. |
| [docs/](../README.md) | Guides and the [dependency license inventory](../licenses/third-party-dependencies.md). |
| [SOURCE_VERSIONS.md](../../SOURCE_VERSIONS.md) | Component versions and source revisions. See [Source and releases](source_and_releases.md). |
| [SOURCE_MANIFEST.json](../../SOURCE_MANIFEST.json) | SHA-256 checksums for imported component files and any file edited here after its snapshot. The [source manifest fields](#source-manifest-fields) table lists its structure. |
| [IMPORT_STATUS.md](../../IMPORT_STATUS.md) | Import status for each component. |

### Source manifest fields

`SOURCE_MANIFEST.json` is regenerated together with [SOURCE_VERSIONS.md](../../SOURCE_VERSIONS.md) by an import refresh, from the snapshot pull requests in this repository's history. [Source and releases](source_and_releases.md) defines snapshots, source projects and import refreshes. Its top-level object has one key, `components`, an array with one object per imported component:

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `name` | String | Yes | Component name, for example `observability`. |
| `destination` | String | Yes | Repository-relative component directory, for example `common/observability`. |
| `destination_repository` | String | Yes | Repository that publishes the snapshot, `NVIDIA-Omniverse/usd-content-workspace`. |
| `release` | String | Yes | Release identifier of the imported snapshot, for example `1.2.7-rc.1` for `storage-service`. A snapshot imported from an untagged source commit can have a `0.0.0-manual.<commit>` identifier, as for `url-normalizer`, whose `version` is still `0.1.0`. |
| `version` | String or `null` | Yes, can be `null` | Component version declared in the snapshot. |
| `source_tag` | String or `null` | Yes, can be `null` | Tag in the component's source project; `null` when the snapshot is untagged. |
| `source_commit` | String | Yes | Source project commit ID. |
| `ignore` | String or `null` | Yes, can be `null` | Ignore file that controlled the export, for example `.publishignore`. |
| `export_policy` | String | Yes | How the source project exported the files. |
| `files` | Object | Yes | Map from component-relative file path to its SHA-256 checksum (hex string). |
| `local_modifications` | Array of objects | No | Present only when files were edited here after the snapshot. The [local modification fields](#local-modification-fields) table defines each entry. |

#### Local modification fields

Each `local_modifications` entry describes one file edited in this repository after the snapshot:

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `path` | String | Yes | Component-relative path of the edited file, for example `crates/axum-observability/Cargo.toml`. |
| `reason` | String | Yes | Why the file was edited here. |
| `source_export_sha256` | String | Yes | SHA-256 checksum (hex) of the file as the source project exported it. |
| `imported_sha256` | String | Yes | SHA-256 checksum (hex) of the file now in this repository. |
