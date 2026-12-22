# v0.2 source snapshot

Use these package identifiers for the planned v0.2 repository release. Record the checkout with `git rev-parse HEAD`. These identifiers can include unpublished builds. For an installation, [capture the running versions](versions-capture-a-deployment.md) and check the [recorded NGC inventory](versions-released-inventory.md) separately.

## Where each version lives

The [service versions page](../../../docs/overview/service_versions.md) and this table read the same sources. A chart's `0.0.0` placeholder, a build tag and an API wire version each have different meanings. For build steps, configuration and tests, use the [workspace skills](../../README.md).

<!-- BEGIN generated service versions -->

| Component | Source version | Declared in |
| --- | --- | --- |
| Storage Service (includes Metadata) | `1.2.6` | [Cargo.toml](../../../storage/reference/storage-service/Cargo.toml) |
| Auto Discovery | `1.3.1` | [Cargo.toml](../../../discovery/reference/discovery-service/operator/Cargo.toml) |
| Event Aggregation | `1.8.0` | [pyproject.toml](../../../notifications/reference/event-aggregation-service/pyproject.toml) |
| Event Consumer | `1.13.0` | [pyproject.toml](../../../notifications/reference/event-consumer-service/pyproject.toml) |
| Envoy auth extension | `2.4.3` | [Cargo.toml](../../../permissions/reference/envoy-auth-extension/Cargo.toml) |
| Microsoft Graph User Info | `0.0.10` | [Cargo.toml](../../../user-identity/reference/microsoft-graph-userinfo-service/Cargo.toml) |
| Permission Service | `0.0.56` | [Cargo.toml](../../../permissions/reference/permission-service/Cargo.toml) |
| Permission UI | `0.0.24` | [package.json](../../../permissions/reference/permission-ui/package.json) |
| Storage Navigator UI | `1.0.6` | [package.json](../../../examples/navigator-ui/package.json) |
| Thumbnail Service and task worker | `0.2.0` | [Cargo.toml](../../../thumbnails/reference/thumbnail-service/Cargo.toml) |
| Static Discovery chart | `2.4.1-rc.6` | [VERSION.toml](../../../discovery/reference/discovery-service/chart/VERSION.toml) |
| Filesystem Storage example | `1.0.0b11` | [pyproject.toml](../../../storage/api/filesystem_example/pyproject.toml) |
| Storage Navigator CLI | `0.1.1` | [package.json](../../../examples/navigator-cli/package.json) |
| Storage Permission UI | `0.0.24` | [package.json](../../../permissions/reference/storage-permission-ui/package.json) |
| Notification common | `8.3.1` | [pyproject.toml](../../../notifications/reference/common/pyproject.toml) |
| Observability | `0.14.0` | [Cargo.toml](../../../common/observability/Cargo.toml) |
| URL normalizer | `0.1.0` | [Cargo.toml](../../../common/url-normalizer/Cargo.toml) |
| Live Edit (external guide pin) | `v0.2.0` | [live-edit.md](../../../docs/getting_started/full/live-edit.md) |
| USD Search (external guide pin) | `1.5.1` | [usd-search.md](../../../docs/getting_started/full/usd-search.md) |

<!-- END generated service versions -->

## Other version sources

- **APIs** — See [API contracts](versions-api-contracts.md) for wire packages and OpenAPI versions. [Storage](../../../storage/api/CHANGELOG.md) and [Metadata](../../../metadata/api/CHANGELOG.md) have separate histories. Use the contract files for [Discovery](../../../discovery/api/proto/) and [Notifications](../../../notifications/api/protos/).
- **Storage Core** — Read each crate's own manifest, including [Core](../../../storage/reference/storage-core/storage-core/Cargo.toml) and [builder](../../../storage/reference/storage-core/storage-core-builder/Cargo.toml).
- **Shared implementations** — Metadata runs in Storage. The [thumbnail worker](../../../thumbnails/reference/thumbnail-service/crates/task-worker/Cargo.toml) inherits the workspace version. Check both notification services' dependency pins against [notification-common](components-notification-common.md).
- **Provenance** — [Import records](../../../SOURCE_VERSIONS.md) describe the last recorded imports and can lag the checkout. Check the manifest at the selected commit before giving version-specific instructions.

For service changes follow the [version update rule](../../../CONTRIBUTING.md#service-version-updates). Report missing or ambiguous identifiers instead of inferring a version from another component.
