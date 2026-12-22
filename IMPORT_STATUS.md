<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Import status

[SOURCE_VERSIONS.md](SOURCE_VERSIONS.md) lists each component's version, source tag and source commit. SOURCE_MANIFEST.json records the SHA-256 of every file in each component directory, and any file edited here after its snapshot.

## Sources

Every component directory is a snapshot written by its source project's release job. The job filters the source through the project's publish rules (ignore file, prepare and verify scripts) and replaces the destination directory. A component directory differs from its latest snapshot only by the files listed under Layout adaptations in [SOURCE_VERSIONS.md](SOURCE_VERSIONS.md).

[SOURCE_VERSIONS.md](SOURCE_VERSIONS.md) also says which snapshots come from a release tag and which from an untagged source commit. `storage/reference/externals/azure-sdk` is a fork of the Azure SDK for Rust that the Storage Service builds against by path.

The [Event Consumer](notifications/reference/event-consumer-service/pyproject.toml) and [Event Aggregation](notifications/reference/event-aggregation-service/pyproject.toml) projects both resolve their pinned `notification-common` dependency from [the shared library](notifications/reference/common/pyproject.toml). See [Service versions](docs/overview/service_versions.md) for the current declarations.

Not part of this repository: the Nucleus migration tool, the archive service, the `simple-nginx` image used by the legacy Discovery chart, and deployment configuration.

The [Storage API snapshot](storage/api/CHANGELOG.md) includes the filesystem example and conformance tests from 1.0.0-beta.11. Both require Python 3.11 or later.

## Licensing and publish rules

- NVIDIA-authored components are licensed under Apache-2.0 ([LICENSE](LICENSE)). Third-party code keeps its own license, for example the MIT-licensed Azure SDK fork; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- Protobuf modules that ship a `buf.yaml` take their dependencies from the public Buf registry (`buf.build`). The Permission Service ships no Buf configuration: its publish rules leave out `buf.yaml`, `buf.gen.yaml` and `buf.lock`, because they reference NVIDIA's private Buf registry. Its build uses the generated Rust code committed in the component, so no Buf step is needed. Regenerating that code needs the source project.
- No Cargo manifest depends on a private registry: first-party crates resolve by path within this repository. Four observability crates still name an NVIDIA registry in their `publish` key; it only affects `cargo publish`.
- References to publicly reachable NVIDIA endpoints are kept: NGC (`nvcr.io`), the Omniverse content servers, and the `nvidia.omniverse.*` protobuf packages.

The public export removes internal issue references from component changelogs and selected test comments. The [export inventory](SOURCE_VERSIONS.md) identifies adjusted files, and the manifest records the checksums of the files that ship.

## Build verification

The workflows in [.github/workflows](.github/workflows) run only when a change touches the paths they cover: on pull requests, and also on pushes for the per-component workflows. `public-build.yml` runs on pull requests and on manual dispatch. The table below says what each workflow builds and tests; Rust suites run through [rust-test.yml](.github/workflows/rust-test.yml), whichever test runner it uses; a component's own README may document further tests that these workflows do not run.

| Component | Workflow | Build | Tests run | Left out |
| --- | --- | --- | --- | --- |
| Storage Service, with storage-core, url-normalizer and the Azure SDK fork | [storage-service.yml](.github/workflows/storage-service.yml) | `cargo check`, container image | Rust library tests (`--workspace --lib`) | Integration tests; one Azure identity test |
| storage-core | [storage-core.yml](.github/workflows/storage-core.yml) | `cargo check` | Rust tests, whole workspace | `storage-core-integration-tests`; one Azure presigned-URL test |
| Permission Service | [permission-service.yml](.github/workflows/permission-service.yml) | `cargo check`, container image | Rust tests, whole workspace | |
| Envoy auth extension | [envoy-auth-extension.yml](.github/workflows/envoy-auth-extension.yml) | `cargo check`, container image | Rust tests, whole workspace | |
| Microsoft Graph User Info Service | [microsoft-graph-userinfo-service.yml](.github/workflows/microsoft-graph-userinfo-service.yml) | `cargo check` | Rust tests, whole workspace | |
| Observability crates | [observability.yml](.github/workflows/observability.yml) | `cargo check` | Rust tests, whole workspace | |
| Thumbnail Service | [thumbnail-service.yml](.github/workflows/thumbnail-service.yml) | `cargo check`, server and task-worker images | Rust tests, whole workspace | Smoke-test and conformance-test crates; three trace-propagation tests |
| url-normalizer | [public-build.yml](.github/workflows/public-build.yml) `url-normalizer-*` | `cargo check` | Rust tests, whole workspace | |
| Discovery operator | [public-build.yml](.github/workflows/public-build.yml) `discovery-operator-*` | `cargo check`, operator, mock and conformance images | Unit tests and the in-process REST API tests | `tests/capabilities_client.rs`, which needs a GripMock server |
| `notification_common`, event consumer and event aggregation services | [public-build.yml](.github/workflows/public-build.yml) `python` | Service and conformance-test images | `pytest` for the library and both services | Their conformance suites are built as wheels and images, not run |
| Discovery conformance packages | [public-build.yml](.github/workflows/public-build.yml) `python`, `docker` | Wheels and images; legacy chart smoke-test image | The operator conformance package's own `pytest` | The conformance suites themselves are not run against a deployment |
| Storage API | [public-build.yml](.github/workflows/public-build.yml) `storage-api` | Filesystem example wheel and image | The conformance suite against the filesystem example | |
| Navigator UI, Navigator CLI, Permission UI, Storage Permission UI | [public-build.yml](.github/workflows/public-build.yml) `node` | `npm run build`, images for Navigator and Permission UI | `vitest` or `npm test` | |
| Helm charts | [public-build.yml](.github/workflows/public-build.yml) `helm` and [release-gates.yml](.github/workflows/release-gates.yml) | `helm lint` and `helm template` | | The legacy static Discovery chart |

Not built by these workflows: the Protobuf and OpenAPI contracts under each area's `api/` directory, which no workflow lints or generates code from. The Metadata snapshot has no conformance suite ([metadata/conformance](metadata/conformance/README.md)).

The [Kubernetes matrix](.github/workflows/k8s-matrix.yml) also deploys Storage and Auto Discovery on kind.

[release-gates.yml](.github/workflows/release-gates.yml) is the merge gate for the ten released services: it builds each service's images and runs `helm lint` and `helm template` on its charts. The build and test workflows above run alongside it, but the gate does not include their test jobs.
