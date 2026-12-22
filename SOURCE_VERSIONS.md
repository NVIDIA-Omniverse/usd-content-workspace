<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Source versions

Each component directory is a snapshot of its source project. The table lists, for every component, the version its package manifest or changelog declares, and the source tag and full source commit of the snapshot now in this repository. `untagged` means the snapshot was taken from a branch commit rather than a release tag.

| Component | Declared version | Source tag | Source commit |
| --- | --- | --- | --- |
| common/observability | `0.14.0` | untagged | `ec17cdeadc88326776c88b30a18b8257df231984` |
| common/url-normalizer | `0.1.0` | untagged | `999bdd3fdfd3ae33bfeb342a20c229b5de27f6ee` |
| discovery/api | — | untagged | `649f6f9e3be72587a86e60f6032645da4e5078ae` |
| discovery/reference/discovery-service/chart | `2.4.1-rc.6` | untagged | `7dc4cc2ca21472aff501db7bbb8a584e11a081d9` |
| discovery/reference/discovery-service/operator | `1.3.1` | `1.3.1-rc.2` | `2a7aa9ff903c6af25360606ab4f38b226fb297b6` |
| examples/navigator-cli | `0.1.1` | untagged | `868a896dff082142e673356308c5112f4d806c6d` |
| examples/navigator-ui | `1.0.6` | `1.0.6` | `7a95328fb6caa074ede3c95eb431d9872071883f` |
| metadata/api | `0.7.0` | `metadata-protos-0.7.0` | `33a44f20979bb3b29a0e4b0442af9ac913312759` |
| notifications/api | — | untagged | `a19417d9c64a6fd682946c84aa13b7f5e27f914e` |
| notifications/reference/common | `8.3.1` | `8.3.1` | `e724fe928e012dbd5024a0fd0d6b5fff5091f34e` |
| notifications/reference/event-aggregation-service | `1.8.0` | untagged | `13bf1dc88879d349d0bb5b10d9a66349d8d19369` |
| notifications/reference/event-consumer-service | `1.13.0` | untagged | `b7e554b0fb00b18d64b6b6d6420a04ecb3bb3abd` |
| permissions/reference/envoy-auth-extension | `2.4.3` | `2.4.3-rc.2` | `bc9c04a4925bc15d4f2bd8875d7dd04ef414f150` |
| permissions/reference/permission-service | `0.0.56` | `0.0.56-rc.1` | `66d3c37769683e6d3e608505de6d8404b064b40b` |
| permissions/reference/permission-ui | `0.0.24` | `0.0.24` | `e912a036ba061e32fef9367bd443faba24a606c1` |
| permissions/reference/storage-permission-ui | `0.0.24` | untagged | `f5871f45848993ecf13615e2ca5d8233a470c0e7` |
| storage/api | `1.0.0-beta.11` | untagged | `5ae0b000f702bf0e8e34c44b308346d361d30c52` |
| storage/reference/externals/azure-sdk | — | untagged | `594f26bb8d84f2ed9068b737d47fd2bb0e93f9fa` |
| storage/reference/storage-core | `0.11.0-alpha.12` | `storage-core-0.11.0-alpha.12` | `311b64f539c9d5b2580dc162227d9176c8acb11a` |
| storage/reference/storage-service | `1.2.6` | `1.2.7-rc.1` | `122bbcc2b0196c526c0c46ef4fc71ea550887435` |
| thumbnails/reference/thumbnail-service | `0.2.0` | `0.2.0` | `ca357b2a01c7879e97051af023fbecff3cd090a6` |
| user-identity/reference/microsoft-graph-userinfo-service | `0.0.10` | `0.0.10` | `a89da95c22f87adc963b594abc473d18ade84f23` |

Each component's file list and SHA-256 checksums are in SOURCE_MANIFEST.json. Original licenses and notices remain with their components.

`common/url-normalizer` and `storage/reference/externals/azure-sdk` (a fork of the Azure SDK for Rust) let the Storage Service build by path in this layout. `discovery/reference/discovery-service/chart` is the legacy discovery catalog chart. Storage Core tags each of its crates; its row shows the tag of the `storage-core` crate, which marks the same commit as the other crate tags of that release.

## Layout adaptations

Component snapshots resolve their first-party dependencies by path within this repository; each source project's publish step applies those rewrites, so they are not local edits. Links to this repository use its public name, `NVIDIA-Omniverse/usd-content-workspace`.

Files edited in this repository after their snapshot, with the original and current checksums in SOURCE_MANIFEST.json:

- `common/observability`: `crates/axum-observability/Cargo.toml`, `crates/otel-asserts/Cargo.toml`, `crates/otel-tools/Cargo.toml`, `crates/tonic-observability/Cargo.toml`

## Public export adjustments

Internal issue identifiers were removed from the following files. The manifest records the exported checksums.

- `discovery/reference/discovery-service/chart/CHANGELOG.md`
- `metadata/api/CHANGELOG.md`
- `notifications/reference/common/CHANGELOG.md`
- `notifications/reference/event-aggregation-service/CHANGELOG.md`
- `notifications/reference/event-consumer-service/CHANGELOG.md`
- `notifications/reference/event-consumer-service/tests/integration_tests/rabbitmq/test_update_durable_queue_bindings.py`
- `permissions/reference/envoy-auth-extension/CHANGELOG.md`
- `storage/api/CHANGELOG.md`
- `storage/reference/storage-core/storage-core-builder/CHANGELOG.md`
- `storage/reference/storage-core/storage-core-integration-tests/CHANGELOG.md`
- `storage/reference/storage-core/storage-core-protos/CHANGELOG.md`
- `storage/reference/storage-core/storage-core-test/CHANGELOG.md`
- `storage/reference/storage-core/storage-core-types/CHANGELOG.md`
- `storage/reference/storage-core/storage-core-util/CHANGELOG.md`
- `storage/reference/storage-core/storage-core/CHANGELOG.md`
- `storage/reference/storage-service/CHANGELOG.md`
- `thumbnails/reference/thumbnail-service/crates/common/src/storage/association.rs`
