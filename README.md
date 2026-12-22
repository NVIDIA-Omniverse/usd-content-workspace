<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# usd-content-workspace — modular content services for your existing storage

**usd-content-workspace** lets your team access, organize, secure and manage shared USD content on the storage and infrastructure you already operate. Its modular APIs and reference services connect your storage to the people, applications and automated pipelines that use your content.

## Start Here

Use the [Quickstart](docs/getting_started/quickstart.rst) to choose a development path. The [local developer deployment](docs/getting_started/dev-cluster.md) includes an [optional kind lab](docs/getting_started/full/lab.md) for testing a USD file and metadata without a cloud account. For your own Kubernetes cluster, follow [Full Deployment](docs/getting_started/deploy.md).

- [Build and deploy the full stack](docs/getting_started/deploy.md) with an agent.
- [Find an API contract and its tests](#documentation) or [implement a compatible service](docs/getting_started/customize.rst).
- [Choose an agent skill](skills/README.md), [troubleshoot a failure](docs/getting_started/full/troubleshooting.md) or [get help](#support).

## Overview

**usd-content-workspace** brings together the services applications use to access and manage USD content on existing storage. The [repo layout](docs/overview/components.md) groups code by capability and links each API specification to the available reference implementations and tests. Storage remains the source of the content; these services add access, policy, metadata, events, and previews around it.

Each component is released here as a snapshot from its own source project. The related Omniverse Content Services repositories are [ovstorage](https://github.com/NVIDIA-Omniverse/ovstorage), [ovpackage](https://github.com/NVIDIA-Omniverse/ovpackage), [ovlive](https://github.com/NVIDIA-Omniverse/ovlive), [usd-caches](https://github.com/NVIDIA-Omniverse/usd-caches), and [usd-search](https://github.com/NVIDIA-Omniverse/usd-search); see [where it fits](docs/overview/content_services.md).

### Capabilities and users

**What you can do with it:**

- **Access content on existing storage** — list, read, write, and manage files and folders through the Storage API, with reference adapters for S3 and Azure Blob Storage. The [filesystem adapter](storage/api/filesystem_example/) keeps its own version history on disk.
- **Apply access policies and resolve identities** — evaluate permissions, authorize bearer tokens through the Envoy auth extension, and look up users and groups in Microsoft Entra ID through the Microsoft Graph-backed User Info Service.
- **Attach metadata and react to changes** — read and write key/value metadata through the Metadata API, and publish and consume events through the notification services over RabbitMQ.
- **Discover endpoints and generate previews** — query available APIs and versions through Discovery; create and associate thumbnails through the Thumbnail Service and its conversion worker.
- **Build and validate compatible services** — start from the Protobuf and OpenAPI contracts, the conformance suites, the Storage Core Rust framework, and the Navigator UI example.

**Who benefits:**

- **Application and simulation developers** — connect content browsers, scene assembly tools, and USD workflows to shared content services.
- **Platform and storage teams** — deploy the services over existing object storage and integrate identity, permissions, and event delivery.
- **ISVs and service implementers** — implement or adapt a service contract and check its behavior with the matching conformance suite.
- **Developers using coding agents** — [ask an agent](docs/agents.md) to choose services, troubleshoot a deployment or check a new adapter.

## Requirements

Use a Linux AMD64 build host with Git, Bash, Docker Buildx and rustup for the service images. Each source workspace selects its own toolchain. The [deployment requirements](docs/getting_started/full/requirements.md) list the additional dependencies for Kubernetes, cloud storage, identity and messaging.

## Getting Started

- [Build an executable](docs/getting_started/local.md) with a coding agent. This is an implementation exercise.
- [Test a filesystem adapter](docs/getting_started/dev-cluster.md) on a private workstation.
- [Deploy the full stack](docs/getting_started/deploy.md) from source, including the optional [Live Edit companion](docs/getting_started/full/live-edit.md).
- [Implement a compatible service](docs/getting_started/customize.rst) and check it against the applicable contracts.

## Documentation

The [documentation index](docs/README.md) links to the guides, [API capabilities](docs/getting_started/choosing_components.md) and [troubleshooting](docs/getting_started/full/troubleshooting.md). The table below maps each contract to its tests and reference implementations.

| Area | Contract and tests | Implementation |
| --- | --- | --- |
| [**Storage**](storage/README.md) | [API](storage/api/README.md)<br>[Conformance](storage/conformance/README.md) | [Storage Service](storage/reference/storage-service/README.md)<br>[Storage Core](storage/reference/storage-core/README.md)<br>[Filesystem example](storage/api/filesystem_example/README.md)<br>[Azure SDK fork](storage/reference/externals/azure-sdk/) |
| [**Permissions**](permissions/README.md) | [API](permissions/api/README.md)<br>[Conformance](permissions/conformance/README.md) | [Permission Service](permissions/reference/permission-service/README.md)<br>[Envoy auth extension](permissions/reference/envoy-auth-extension/README.md)<br>[Permission UI](permissions/reference/permission-ui/README.md)<br>[Storage permission UI](permissions/reference/storage-permission-ui/README.md) |
| [**User identity**](user-identity/README.md) | [API](user-identity/api/README.md)<br>[Conformance](user-identity/conformance/README.md) | [Microsoft Graph User Info Service](user-identity/reference/microsoft-graph-userinfo-service/README.md) |
| [**Metadata**](metadata/README.md) | [API](metadata/api/README.md) | [Storage Service](storage/reference/storage-service/docs/helm/storage-metadata.rst) |
| [**Notifications**](notifications/README.md) | [API](notifications/api/README.md)<br>Conformance ([publish](notifications/reference/event-aggregation-service/conformance_tests/), [consumer](notifications/reference/event-consumer-service/conformance_tests/))<br>[Usage guide](notifications/reference/event-consumer-service/docs/index.md) | [Event Aggregation Service](notifications/reference/event-aggregation-service/README.md)<br>[Event Consumer Service](notifications/reference/event-consumer-service/README.md)<br>[Shared library](notifications/reference/common/README.md) |
| [**Discovery**](discovery/README.md) | [API](discovery/api/README.md)<br>[Conformance runner](discovery/reference/discovery-service/operator/conformance/README.md) | [Discovery operator](discovery/reference/discovery-service/operator/README.md)<br>[Legacy discovery chart](discovery/reference/discovery-service/chart/README.md) |
| [**Thumbnails**](thumbnails/README.md) | [API](thumbnails/api/README.md)<br>[Conformance](thumbnails/conformance/README.md) | [Thumbnail Service and conversion worker](thumbnails/reference/thumbnail-service/README.md) |
| **Shared libraries** (`common/`) | — | [Observability](common/observability/README.md)<br>[URL normalizer](common/url-normalizer/README.md) |
| [**Client examples**](examples/README.md) | — | [Navigator UI](examples/navigator-ui/README.md)<br>[Navigator CLI](examples/navigator-cli/README.md) |

## Examples

Use [Storage Navigator in a browser](docs/getting_started/full/navigator.md) or [build the Navigator CLI](docs/getting_started/full/navigator.md#build-the-command-line-client). The [Discovery example](docs/getting_started/discovery.md) implements a capabilities endpoint and tests its inventory.

## Agent Skills

Start with [AGENTS.md](AGENTS.md) and the [workspace skills](skills/README.md). The [agent guide](docs/agents.md) includes prompts and verification steps.

## Releases

See the [changelog](CHANGELOG.md), [component revisions](SOURCE_VERSIONS.md), [source manifest](SOURCE_MANIFEST.json) and [import status](IMPORT_STATUS.md). Each component is a separate pre-release snapshot. APIs and configuration can change between revisions. Compare [source and release versions](docs/overview/source_and_releases.md) before using [prebuilt artifacts](https://catalog.ngc.nvidia.com/orgs/nvidia/teams/omniverse/collections/storage_apis).

## Support

Report bugs through GitHub Issues. Maintainers review issues on a best-effort basis. Response times vary. Report vulnerabilities privately through [SECURITY.md](SECURITY.md).

## Contributing

This project does not currently accept contributions or feature requests. See [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md).

## License

- **Source:** all NVIDIA-authored code, in every component, is under the [Apache License 2.0](LICENSE). Components carry their own LICENSE files.
- **Third-party components:** keep their original licenses and notices, for example the MIT-licensed [Azure SDK fork](storage/reference/externals/azure-sdk/LICENSE) and the vendored Envoy and xDS protobuf definitions. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) and the [dependency license inventory](docs/licenses/third-party-dependencies.md).

*usd-content-workspace · Omniverse Content Services · Copyright (c) 2026 NVIDIA Corporation.*
