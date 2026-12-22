<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Changelog

This file records releases of the usd-content-workspace repository as a whole. A repository release is a tagged snapshot of every component directory at once. It is not a combined build: each component keeps its own version, changelog and release cadence, and the versions in a repository release are the ones recorded in [SOURCE_VERSIONS.md](SOURCE_VERSIONS.md) at the tagged commit.

Repository releases are tagged `vMAJOR.MINOR.PATCH`, with a numbered release candidate suffix such as `-rc1`. While the repository is in pre-release, a minor version can contain breaking changes in any component.

## [0.2.0] - 2026-12-22

### Added

- [Developer guides](docs/README.md) for running local processes, testing a Python adapter on MicroK8s, and deploying the reference services to a configured Kubernetes cluster, including Amazon EKS and Azure AKS.
- A [service version inventory](docs/overview/service_versions.md) generated from the same declarations as the workspace skill. The [update instructions](CONTRIBUTING.md#service-version-updates) cover the optional pre-commit hook and CI checks.
- A [task index](skills/usd-content-workspace-expert/references/developer-guide.md) connecting the agent skill to the guides, including configuration, API contracts and integration checks.

### Changed

- The [workspace expert](skills/usd-content-workspace-expert/SKILL.md) now handles local processes as a [deployment path](skills/usd-content-workspace-expert/references/deploy-local-process.md). Users of the former standalone skill should open the workspace expert.

- Component snapshots updated since 0.1.0. [SOURCE_VERSIONS.md](SOURCE_VERSIONS.md) records the source tag and commit of each; changes inside a component are in its own changelog (see 0.1.0 below).

  | Component | 0.1.0 | 0.2.0 |
  | --- | --- | --- |
  | [Storage API](storage/api/README.md) | `1.0.0-beta.6` | `1.0.0-beta.11` |
  | [Storage Service](storage/reference/storage-service/README.md) | `1.2.3` | `1.2.6` |
  | [Storage Core](storage/reference/storage-core/README.md) | `0.11.0-alpha.1` | `0.11.0-alpha.12` |
  | [Azure SDK fork](storage/reference/externals/azure-sdk/) | — | — (new snapshot) |
  | [Permission Service](permissions/reference/permission-service/README.md) | `0.0.54` | `0.0.56` |
  | [Envoy auth extension](permissions/reference/envoy-auth-extension/README.md) | `2.4.1` | `2.4.3` |
  | [Permission UI](permissions/reference/permission-ui/README.md) | `0.0.23` | `0.0.24` |
  | [Microsoft Graph User Info Service](user-identity/reference/microsoft-graph-userinfo-service/README.md) | `0.0.9` | `0.0.10` |
  | [Metadata API](metadata/api/README.md) | `0.3.0` | `0.7.0` |
  | [Notification APIs](notifications/api/README.md) | — | — (new snapshot) |
  | [Event Aggregation Service](notifications/reference/event-aggregation-service/README.md) | `1.7.0` | `1.8.0` |
  | [Event Consumer Service](notifications/reference/event-consumer-service/README.md) | `1.12.0` | `1.13.0` |
  | [Notification shared library](notifications/reference/common/README.md) | `7.0.0` | `8.3.1` |
  | [Discovery API](discovery/api/README.md) | — | — (new snapshot) |
  | [Discovery operator](discovery/reference/discovery-service/operator/README.md) | `1.2.0` | `1.3.1` |
  | [Legacy discovery chart](discovery/reference/discovery-service/chart/README.md) | `2.4.1-rc.5` | `2.4.1-rc.6` |
  | [Thumbnail Service and conversion worker](thumbnails/reference/thumbnail-service/README.md) | `0.1.0` | `0.2.0` |
  | [URL normalizer](common/url-normalizer/README.md) | `0.1.0` | `0.1.0` (new snapshot) |
  | [Navigator UI](examples/navigator-ui/README.md) | `1.0.4` | `1.0.6` |
  | [Navigator CLI](examples/navigator-cli/README.md) | `0.1.1` | `0.1.1` (new snapshot) |

  Observability (`0.14.0`) and the Storage permission UI (`0.0.24`) are unchanged. Versions are the ones the components declare; some snapshots are release candidates of the next version, for example Storage Service `1.2.7-rc.1`, as their source tags in SOURCE_VERSIONS.md show.
- The third-party dependency license inventory is regenerated from the current lockfiles by [docs/licenses/generate_inventory.py](docs/licenses/generate_inventory.py).

### Removed

- The `repo_man` launcher and bootstrapper files, which are no longer part of any component snapshot, and their entry in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## [0.1.0] - 2026-10-20

First public release of usd-content-workspace, as experimental pre-release source.

### Added

- APIs, reference services, conformance suites and client examples for Omniverse Content Services, organized by API area:

  | Area | Components | Declared version |
  | --- | --- | --- |
  | Storage | [Storage API](storage/api/README.md) | `1.0.0-beta.6` |
  | | [Storage Service](storage/reference/storage-service/README.md) | `1.2.3` |
  | | [Storage Core](storage/reference/storage-core/README.md) | `0.11.0-alpha.1` |
  | | [Azure SDK fork](storage/reference/externals/azure-sdk/) | — |
  | Permissions | [Permission Service](permissions/reference/permission-service/README.md) | `0.0.54` |
  | | [Envoy auth extension](permissions/reference/envoy-auth-extension/README.md) | `2.4.1` |
  | | [Permission UI](permissions/reference/permission-ui/README.md) | `0.0.23` |
  | | [Storage permission UI](permissions/reference/storage-permission-ui/README.md) | `0.0.24` |
  | User identity | [Microsoft Graph User Info Service](user-identity/reference/microsoft-graph-userinfo-service/README.md) | `0.0.9` |
  | Metadata | [Metadata API](metadata/api/README.md) | `0.3.0` |
  | Notifications | [Notification APIs](notifications/api/README.md) | — |
  | | [Event Aggregation Service](notifications/reference/event-aggregation-service/README.md) | `1.7.0` |
  | | [Event Consumer Service](notifications/reference/event-consumer-service/README.md) | `1.12.0` |
  | | [Notification shared library](notifications/reference/common/README.md) | `7.0.0` |
  | Discovery | [Discovery API](discovery/api/README.md) | — |
  | | [Discovery operator](discovery/reference/discovery-service/operator/README.md) | `1.2.0` |
  | | [Legacy discovery chart](discovery/reference/discovery-service/chart/README.md) | `2.4.1-rc.5` |
  | Thumbnails | [Thumbnail Service and conversion worker](thumbnails/reference/thumbnail-service/README.md) | `0.1.0` |
  | Shared libraries | [Observability](common/observability/README.md) | `0.14.0` |
  | | [URL normalizer](common/url-normalizer/README.md) | `0.1.0` |
  | Client examples | [Navigator UI](examples/navigator-ui/README.md) | `1.0.4` |
  | | [Navigator CLI](examples/navigator-cli/README.md) | `0.1.1` |

  A dash means the component declares no version; [SOURCE_VERSIONS.md](SOURCE_VERSIONS.md) records its source commit. Snapshots can include changes made after the declared version.
- Agent skills for the stack, starting from the [usd-content-workspace expert skill](skills/usd-content-workspace-expert/SKILL.md).
- Documentation under [docs/](docs/README.md): getting-started guides, an overview and component map, and the third-party dependency license inventory.
- Repository files for public release: [LICENSE](LICENSE) (Apache-2.0 for all NVIDIA-authored code), [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md), [SECURITY.md](SECURITY.md), [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

### Component changes

Changes inside a component are recorded in its own changelog, where it keeps one:

- Storage: [Storage API](storage/api/CHANGELOG.md), [Storage Service](storage/reference/storage-service/CHANGELOG.md), and the Storage Core crates, for example [storage-core](storage/reference/storage-core/storage-core/CHANGELOG.md).
- Permissions: [Permission Service](permissions/reference/permission-service/CHANGELOG.md), [Envoy auth extension](permissions/reference/envoy-auth-extension/CHANGELOG.md), [Permission UI](permissions/reference/permission-ui/CHANGELOG.md).
- User identity: [Microsoft Graph User Info Service](user-identity/reference/microsoft-graph-userinfo-service/CHANGELOG.md).
- Metadata: [Metadata API](metadata/api/CHANGELOG.md).
- Notifications: [Event Aggregation Service](notifications/reference/event-aggregation-service/CHANGELOG.md), [Event Consumer Service](notifications/reference/event-consumer-service/CHANGELOG.md), [shared library](notifications/reference/common/CHANGELOG.md).
- Discovery: [legacy discovery chart](discovery/reference/discovery-service/chart/CHANGELOG.md).
- Shared libraries: [Observability](common/observability/CHANGELOG.md).
- Client examples: [Navigator UI](examples/navigator-ui/CHANGELOG.md).

The Discovery operator, the Discovery and Notification APIs, the Thumbnail Service, the Storage permission UI, the Navigator CLI and the URL normalizer keep no changelog; their README and the source commit in [SOURCE_VERSIONS.md](SOURCE_VERSIONS.md) identify the snapshot.
