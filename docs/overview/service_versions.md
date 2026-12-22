<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Service versions

Use this table to identify the code you build from this checkout. Each service has its own version. A repository tag marks one commit of this repository, and so one set of component snapshots imported from their source projects. [Source and releases](source_and_releases.md) defines snapshots and source projects. For a reproducible build, record the checkout commit with `git rev-parse HEAD` alongside these versions. Several commits can share one package version.

The [generator script](../../.github/scripts/service_versions.py) writes the table between the generated-table markers from the files in the **Declared in** column. CI rejects hand edits to it.

| Column | Meaning |
| --- | --- |
| Component | First the ten components that the NGC publish workflow builds as images and charts. NGC is the NVIDIA GPU Cloud container and chart registry. Those ten are the keys of the `components` object in [ngc-publish.json](../../.github/ngc-publish.json); each key holds the `images` and `charts` that the workflow publishes. Then related charts, libraries and examples. The [component map](components.md) describes each component. The *Static Discovery chart* row is the legacy Discovery chart that serves a fixed catalog, not the Auto Discovery operator. Rows marked *(external guide pin)* show the version that a guide in this repository pins for code kept outside it. |
| Source version | The version declared in the linked file at this checkout: `version` under `[package]` or `[workspace.package]` in `Cargo.toml`, under `[project]` or `[tool.poetry]` in `pyproject.toml`, or at the top level of `package.json` and `VERSION.toml`. For a guide pin, the `git clone --branch` or `helm pull --version` value in that guide. Prerelease suffixes such as `-rc.6` or `b9` can appear. |
| Declared in | Link to the file that declares the version. |

<!-- BEGIN generated service versions -->

| Component | Source version | Declared in |
| --- | --- | --- |
| Storage Service (includes Metadata) | `1.2.6` | [Cargo.toml](../../storage/reference/storage-service/Cargo.toml) |
| Auto Discovery | `1.3.1` | [Cargo.toml](../../discovery/reference/discovery-service/operator/Cargo.toml) |
| Event Aggregation | `1.8.0` | [pyproject.toml](../../notifications/reference/event-aggregation-service/pyproject.toml) |
| Event Consumer | `1.13.0` | [pyproject.toml](../../notifications/reference/event-consumer-service/pyproject.toml) |
| Envoy auth extension | `2.4.3` | [Cargo.toml](../../permissions/reference/envoy-auth-extension/Cargo.toml) |
| Microsoft Graph User Info | `0.0.10` | [Cargo.toml](../../user-identity/reference/microsoft-graph-userinfo-service/Cargo.toml) |
| Permission Service | `0.0.56` | [Cargo.toml](../../permissions/reference/permission-service/Cargo.toml) |
| Permission UI | `0.0.24` | [package.json](../../permissions/reference/permission-ui/package.json) |
| Storage Navigator UI | `1.0.6` | [package.json](../../examples/navigator-ui/package.json) |
| Thumbnail Service and task worker | `0.2.0` | [Cargo.toml](../../thumbnails/reference/thumbnail-service/Cargo.toml) |
| Static Discovery chart | `2.4.1-rc.6` | [VERSION.toml](../../discovery/reference/discovery-service/chart/VERSION.toml) |
| Filesystem Storage example | `1.0.0b11` | [pyproject.toml](../../storage/api/filesystem_example/pyproject.toml) |
| Storage Navigator CLI | `0.1.1` | [package.json](../../examples/navigator-cli/package.json) |
| Storage Permission UI | `0.0.24` | [package.json](../../permissions/reference/storage-permission-ui/package.json) |
| Notification common | `8.3.1` | [pyproject.toml](../../notifications/reference/common/pyproject.toml) |
| Observability | `0.14.0` | [Cargo.toml](../../common/observability/Cargo.toml) |
| URL normalizer | `0.1.0` | [Cargo.toml](../../common/url-normalizer/Cargo.toml) |
| Live Edit (external guide pin) | `v0.2.0` | [live-edit.md](../getting_started/full/live-edit.md) |
| USD Search (external guide pin) | `1.5.1` | [usd-search.md](../getting_started/full/usd-search.md) |

<!-- END generated service versions -->

## Which version should I use?

- **Building from source** — Use the version in the file linked from the **Declared in** column. The image helper in [Build the service images](../getting_started/full/build.md) tags images with your chosen build revision. A placeholder such as `0.0.0` in a chart does not identify the service build.
- **Connecting a client** — Check the [Discovery API](../getting_started/discovery.md) catalog for supported API versions. For example, the Storage Service package and the [Metadata API](../../metadata/api/) it implements use independent version numbers. The [Thumbnail Service task worker](../../thumbnails/reference/thumbnail-service/crates/task-worker/Cargo.toml) inherits the Thumbnail Service workspace version.
- **Installing published artifacts** — Check the chart and image for the release you selected. Source versions can include prereleases and unpublished changes. Live Edit and USD Search use the versions selected in their linked guides. Their source lives outside this repository.
- **Checking an existing installation** — Compare the deployed image digest, chart version and advertised APIs with your deployment records. The checkout cannot tell you what is running.

## Check the table against your checkout

Before you begin, start a terminal at the repository root and install Python 3.11 or newer. Run the script with `python3`. If `python3` is older than 3.11, the script restarts itself with `python3.11` or, if that is absent, `python3.12`.

1. Run the check:

   ```bash
   # Run in a Bash terminal.
   python3 .github/scripts/service_versions.py
   ```

   **Expected result.** The command prints nothing and exits with status 0. The table matches the declared versions.

| Output | Cause | Fix |
| --- | --- | --- |
| `Stale service versions in` followed by a page, then `Run python3.11 .github/scripts/service_versions.py --write and commit both tables.` | A declared version changed after the table was generated. | Follow [Service version updates](../../CONTRIBUTING.md#service-version-updates) to regenerate both tables. |
| `Service version check failed:` followed by a file path and reason | A declared version is missing or invalid, a guide pin is not unique, or a page lost its table markers. | Correct the named file. Make component changes in the component's source project. Do not edit the generated table by hand. |
| `Service version checks require Python 3.11 or newer.` | `python3` is older than 3.11 and neither `python3.11` nor `python3.12` is on `PATH`. | Make `python3` a 3.11 or newer interpreter, or install `python3.11` or `python3.12`, then rerun the check. |

See [Source and releases](source_and_releases.md) for snapshot provenance and [Service version updates in CONTRIBUTING.md](../../CONTRIBUTING.md#service-version-updates) for how to refresh this table.
