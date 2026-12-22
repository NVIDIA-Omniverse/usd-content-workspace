# Component maps

Each page maps one component to its docs, Helm chart, API contracts, changelog, and tests in this repository, and states the released and snapshot versions it applies to. Read [versions-index.md](versions-index.md) before quoting a version from any of them.

| Area | Component | Map |
| --- | --- | --- |
| Storage | Storage API (contracts, conformance suite, Python filesystem reference) | [components-storage-api.md](components-storage-api.md) |
| Storage | Storage Core (Rust library for building storage services) | [components-storage-core.md](components-storage-core.md) |
| Storage | NVIDIA Storage Service | [components-storage-service.md](components-storage-service.md) |
| Metadata | Metadata API | [components-metadata-api.md](components-metadata-api.md) |
| Discovery | Auto Discovery operator and legacy Discovery chart | [components-discovery.md](components-discovery.md) |
| Permissions and identity | Permission Service | [components-permission-service.md](components-permission-service.md) |
| Permissions and identity | Envoy auth extension | [components-envoy-auth-extension.md](components-envoy-auth-extension.md) |
| Permissions and identity | Permission UI and Storage Permission UI | [components-permission-ui.md](components-permission-ui.md) |
| Permissions and identity | Microsoft Graph User Info Service | [components-userinfo-service.md](components-userinfo-service.md) |
| Notifications | notification-protos (API contracts) | [components-notification-protos.md](components-notification-protos.md) |
| Notifications | notification-common | [components-notification-common.md](components-notification-common.md) |
| Notifications | Event Aggregation Service | [components-event-aggregation-service.md](components-event-aggregation-service.md) |
| Notifications | Event Consumer Service | [components-event-consumer-service.md](components-event-consumer-service.md) |
| Thumbnails | Thumbnail Service | [components-thumbnail-service.md](components-thumbnail-service.md) |
| Shared | Observability and URL normalizer (`common/`) | [components-common-libraries.md](components-common-libraries.md) |
| Clients | Storage Navigator | [components-navigator.md](components-navigator.md) |
| External | Omniverse Client Library (Kit integration) | [components-client-library.md](components-client-library.md) |
| External | USD Search (experimental) | [Deployment and access limits](use-related-experts.md#usd-search) |
| External | Live Edit | [components-live-edit.md](components-live-edit.md) |

Every component is a reference implementation. To replace one with your own service, see [stack-replaceable-and-modular.md](stack-replaceable-and-modular.md).
