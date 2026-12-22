<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Upgrade from 0.x to 1.0

This guide moves a deployment and its clients from usd-content-workspace 0.1.0 to 1.0.0. It lists every change that needs action, who must act, and what to change, with before and after examples. Migrating content from Omniverse Nucleus is a different task; see the [Nucleus migration reference](../../skills/usd-content-workspace-expert/references/operate-migration.md).

Status of this guide: written against the 1.0.0 release candidate. Component versions are final when the 1.0.0 tag is cut; [Known issues](known-issues.md) lists the open defects of 1.0.0.

Three roles act on these changes:

| Role | Meaning |
| --- | --- |
| Deployer | Installs and configures the services with Helm. |
| Client developer | Writes an application that calls the APIs. |
| Custom implementer | Builds a replacement service against an API contract, as described in [Customize](../getting_started/customize.rst). |

## Component versions

A release is a tagged snapshot of every component directory. Each component keeps its own version. Several 0.1.0 directories were snapshots that included unreleased work, so this guide compares the files at the `v0.1.0` tag with the files in 1.0.0, not only the version numbers.

| Component | 0.1.0 | 1.0.0 candidate |
| --- | --- | --- |
| Storage API | 1.0.0-beta.6 | 1.0.0-beta.9 |
| Storage Service | 1.2.3, with unreleased changes | 1.2.6 |
| Metadata API | 0.3.0 | 0.7.0 |
| Auto Discovery operator | 1.2.0 | 1.3.1 |
| Event Aggregation Service | 1.7.0 | 1.8.0 |
| Event Consumer Service | 1.12.0 | 1.13.0 |
| notification-common library | 7.0.2 | 8.3.1 |
| Permission Service | 0.0.54, with unreleased changes | 0.0.56 |
| Envoy auth extension | 2.4.1, with unreleased changes | 2.4.3 |
| Permission UI | 0.0.23 | 0.0.24 |
| Microsoft Graph User Info Service | 0.0.9 | 0.0.10 |
| Thumbnail Service | 0.1.0 | 0.2.0 |
| Storage Navigator | 1.0.4 | 1.0.6 |

The [Service versions](service_versions.md) page lists the version each component declares in the current checkout, generated from its manifest. Use it to confirm the right-hand column at the release you install.

The Discovery API protocol buffers, the legacy Discovery chart, the Navigator CLI, the storage permission UI and the shared Rust libraries are unchanged. No component raises the minimum Kubernetes version; Kubernetes 1.29 or later was already required by 0.1.0.

## Before you begin

1. Record what is installed: chart versions, image tags and digests, and the effective values of every release.

   ```bash
   # Run in a Bash terminal with access to the cluster.
   helm list -n storage-apis -o json > installed-releases.json
   for release in $(jq -r '.[].name' installed-releases.json); do
     helm get values "$release" -n storage-apis -o yaml > "$release.installed-values.yaml"
   done
   ```

   Expect one `.installed-values.yaml` file per release. These files contain secret references; store them securely. They are your rollback target.

2. Back up the state that a rollback cannot restore: the Storage Service metadata database, the Permission Service database, RabbitMQ definitions and durable queues, and Valkey.

3. Read the sections below for every component you run. Each section starts with the changes that can stop a service or change its behavior without an error.

## Upgrade order

Upgrade in this order, and verify each step before the next:

1. **Valkey or Redis**, if the Storage Service metadata L2 cache is enabled: move to Valkey 9.0 or later, or Redis 8.4 or later.
2. **Permission Service** 0.0.56.
3. **Storage Service** 1.2.6.
4. **Event Aggregation Service** 1.8.0 and **Event Consumer Service** 1.13.0.
5. **Auto Discovery operator** 1.3.1.
6. **Envoy auth extension**, **Thumbnail Service**, **User Info Service**, **Permission UI** and **Storage Navigator**.
7. **RabbitMQ 4.3**, if you plan that broker upgrade: only after step 4 is complete on every pod.
8. **Clients**: regenerate code from the 1.0 contracts, as described in [Client changes](#client-changes).

After each step, run the conformance suite or smoke test for that service, as described in [Customize](../getting_started/customize.rst), and repeat the [connect-your-application checks](../getting_started/integrate.md).

## Storage Service

| Change | Who must act | Action |
| --- | --- | --- |
| The metadata L2 cache needs Valkey 9.0 or later, or Redis 8.4 or later. With `config.metadataCache.l2Enabled`, the service checks for the `HPEXPIRE` command at startup and refuses to start otherwise. | Deployer, if the L2 cache is on | Upgrade Valkey first, or turn the L2 cache off. |
| PostgreSQL migration `0003` runs in the bootstrap init container. It adds tables and a trigger on the `metadata` table and waits for a lock on that table with no time limit. | Deployer, PostgreSQL backend | Before the upgrade, end long-running and idle-in-transaction sessions on `metadata`. Watch the init container during the upgrade. Back up the database. |
| Per-version metadata in Cosmos DB and DynamoDB backends is not migrated and is unreachable after the upgrade. | Deployer, Cosmos DB or DynamoDB backend | Export per-version metadata before the upgrade if you need it. |
| `created_timestamp` is recorded only when `config.resourceAttribution.enabled` is `true`. The default is `false`. | Deployer | Enable it to keep `created_timestamp`, as shown below. Enable it only behind the Envoy auth extension, which sets the user header. |
| Metadata is keyed by resource location. A versioned address (`?version-id=`) has its own metadata and no longer reads the metadata of the plain address. | Client developer | Read per-version metadata through the versioned address. |
| Azure Blob Storage endpoints advertise one route per container. | Deployer; client developers that call `ListRoutes` | Set `routesGranularity: account` to keep one route per storage account, as shown below. |
| REST metadata batch results use `success` and `error`, in lower case. | Client developer, REST metadata | Parse the lower-case member names. |
| An invalid entry rejects the whole metadata batch. A `+` in a metadata address stays a `+`. An empty `version-id` is rejected. | Client developer | Send valid entries; encode a space as `%20`. |
| A `fail_if_exists` redirect or multipart write to an existing object returns `409` (`ALREADY_EXISTS`) before the upload. A v1alpha write with native metadata returns `501` (`UNIMPLEMENTED`). | Client developer | Handle both status codes. |
| The service refuses to start if the new access log (`observability.logging.access`) captures `Authorization`, `Proxy-Authorization` or `Cookie`. | Deployer, if you enable the access log | Do not map credential headers. |

To keep recording `created_timestamp`, add this to the Storage Service values file:

```yaml
# Storage Service values file. Extends your existing config: block.
config:
  resourceAttribution:
    enabled: true
    userIdHeader: "user-id"
```

To keep one `ListRoutes` entry per Azure storage account, set `routesGranularity` on each Azure endpoint. This example extends an endpoint named `assets`:

```yaml
# Storage Service values file. Extends the existing azureBlob endpoint named "assets".
config:
  storage:
    azureBlob:
      endpoints:
        assets:
          routesGranularity: account
```

The [Storage Service migration notes](../../storage/reference/storage-service/docs/helm/migration.rst) give the full rollback rules: the service can roll back to 1.2.5 because every write still fills the legacy metadata row.

## Permission Service and Envoy auth extension

| Change | Who must act | Action |
| --- | --- | --- |
| In PostgreSQL mode with more than one replica, the chart fails to render unless both `notifications.publisher.enabled` and `notifications.consumer.enabled` are `true`. | Deployer | Enable both, or run one replica. |
| Invalid names in `database.init.services` stop startup. Resource types must be Cedar entity type names, such as `my_type`, not `my-type`. Service names must not contain `:`. | Deployer | Rename such entries before the upgrade. |
| The default `database.init.services` registers the `MetadataNamespace` resource type for `storage-service`. | Deployer who overrides `database.init.services` | Add `MetadataNamespace` if you use Storage metadata namespace permissions. |
| During the rolling upgrade, old replicas answer some requests with `500` and `cached plan must not change result type` until they are replaced. | Deployer | Upgrade in a low-traffic window. |
| When the identity provider is unreachable or returns `429` or `5xx`, the service answers `503` (`UNAVAILABLE`) instead of `401`. | Client developer | Retry on `503`. |
| A policy of the form `resource is Type in Type::"url"` always treats the URL as a folder. | Policy author | Write single-resource policies as `resource == Type::"url"`. |
| OpenAPI operation IDs are renamed, for example `get_policies_paginated_api` becomes `list_policies`. | Client developer using generated code | Regenerate the client. |
| The Envoy auth extension image is renamed from `envoy-auth-ext` to `envoy-auth-extension`, and its telemetry service name changes the same way. | Deployer who pins `image.repository`; dashboard owners | Update the image name and dashboards. |
| The Permission UI chart drops the top-level `imagePullSecrets` value. | Deployer | Use `image.pullSecrets`. |

Before and after, for a two-replica Permission Service on PostgreSQL:

```yaml
# Before (0.1.0): renders with notifications disabled.
replicaCount: 2
database:
  type: postgres
```

```yaml
# After (1.0.0): two replicas need both notification clients.
replicaCount: 2
database:
  type: postgres
notifications:
  publisher:
    enabled: true
    endpoint: "http://event-aggregation-service:50051"
  consumer:
    enabled: true
    endpoint: "http://event-consumer-service:50051"
```

Before and after, for the Envoy auth extension image:

```yaml
# Before (0.1.0)
image:
  repository: "nvcr.io/nvidia/omniverse/envoy-auth-ext"
```

```yaml
# After (1.0.0)
image:
  repository: "nvcr.io/nvidia/omniverse/envoy-auth-extension"
```

## Notifications

| Change | Who must act | Action |
| --- | --- | --- |
| `principalSource` defaults to `jwtUnverified` in both services, and `allowUnverifiedJwt` is removed. In 0.1.0, an empty `principalSource` selected `jwt`, which verifies tokens in the service, whenever OpenID was configured. | Deployer of both services | Decide where tokens are verified. To keep verification in the service, set `principalSource: jwt`. To rely on the Envoy auth extension, make sure every path to the pods passes through it, for example with a NetworkPolicy. Remove `allowUnverifiedJwt`. |
| The gRPC publish calls reject an `event_type` with characters outside `A-Z`, `a-z`, `0-9`, `.`, `_` and `-` with `INVALID_ARGUMENT`. One invalid event rejects the whole batch. | Client developer publishing over gRPC | Rename such event types in publishers, consumer filters and `EventType` policies first. |
| Logs go to standard output only. OTLP log export (`telemetry.otlp_logs_endpoint`) is removed. | Deployer | Collect logs from the container output. |
| The log level moves to `observability.logging.level`. The `telemetry` block and top-level `logging.level` still work but are deprecated. | Deployer | Move the settings. |
| Event Consumer 1.13.0: the policy hook needs `policyHook.activeDeadlineSeconds` of at least `270`, and a custom dead-letter policy moves into `policyHook.deadLetterPolicy.definition`. Out-of-range settings stop the service. | Deployer | Follow the upgrade steps in the [Event Consumer changelog](../../notifications/reference/event-consumer-service/CHANGELOG.md). |
| REST `operationId` names change, for example to `publish_event`. Paths and payloads do not change. | Client developer using generated code | Regenerate the client. |
| `GET /api/v1beta/events/stream-durable` returns HTTP `403` before the stream opens, instead of an SSE `error` event. | Client developer | Handle `403`. |

Before and after, for a deployment that verified tokens in the service:

```yaml
# Before (0.1.0): empty principalSource selected jwt because OpenID is set.
principalSource: ""
openId:
  openIdConfigurationUri: "https://login.microsoftonline.com/example-tenant/v2.0/.well-known/openid-configuration"
```

```yaml
# After (1.0.0): select jwt explicitly to keep verification in the service.
principalSource: jwt
openId:
  openIdConfigurationUri: "https://login.microsoftonline.com/example-tenant/v2.0/.well-known/openid-configuration"
```

## Discovery

| Change | Who must act | Action |
| --- | --- | --- |
| The Auto Discovery chart creates a Role and RoleBinding in each watched namespace instead of a ClusterRole. Every namespace in `config.kubeNamespace` must exist at install time. | Deployer | Create the namespaces first, or set `rbac.clusterWide: true` to keep the cluster-wide role. |
| Services without a gRPC port are queried over REST with the `discovery.omniverse.nvidia.com/rest-port` annotation. | Deployer, optional | Annotate REST-only services. |
| A service with an invalid `grpc-port` annotation and no port named `grpc` is skipped. | Deployer | Fix annotation values. |

```yaml
# Before (0.1.0): one ClusterRole for all namespaces.
rbac:
  create: true
```

```yaml
# After (1.0.0): keep the cluster-wide role, for example when a watched namespace is created later.
rbac:
  create: true
  clusterWide: true
```

If a namespace is missing, the install fails with `namespaces "storage-apis" not found`, or the operator logs `services is forbidden`.

## Thumbnails, User Info and Storage Navigator

| Change | Who must act | Action |
| --- | --- | --- |
| Thumbnail Service: the metric `thumbnail_worker_conversion_milliseconds_total` is replaced by the histogram `thumbnail_worker_conversion_duration_seconds`. | Dashboard owners | Update dashboards and alerts. |
| Thumbnail Service: `CreateThumbnails` returns `202` with only `failed` entries. | Client developer | Read results with `GET /v1alpha/thumbnails`. |
| User Info Service: a new `v1beta` API, identical to `v1alpha`, is served beside it. `openapi.yaml` now describes `v1beta`; `v1alpha` moved to `openapi-v1alpha.yaml`. | Client developer | Move to `/api/v1beta`. |
| User Info Service: listing the groups of an unknown user returns `404` when membership caching is on. | Client developer | Handle `404`. |
| User Info Service: `serviceIdentity.accessTokenFile.pollInterval` is removed. | Deployer | Remove it from values. |
| Storage Navigator: a missing `config.json` shows a configuration error instead of starting with defaults. | Deployer not using the Helm chart | Serve a `config.json`. |

## Client changes

### Storage API: plan the move to v1beta2

The Storage API adds `v1beta2` for FileObject, FileFolder and Versioning. It addresses data by `resource_address` and checks it with an `etag`, and it has no resource identity. `v1alpha` and `v1beta` keep working, but their resource-identity fields and calls are deprecated, as is the `v1alpha` Metadata API inside Storage. New clients should use `v1beta2`.

| Deprecated in v1alpha and v1beta | Use in v1beta2 |
| --- | --- |
| `resource_identity` | `resource_address` plus `etag`; `versioned_resource_address` for one exact version |
| `Read` by identity | `Read` by plain or versioned address |
| `ReadFromAddress` | `Read` |
| `previous_version` | `if_match_etag` on `Write` and `Delete`; `if_match_destination_etag` on `Copy` |

Do not send `previous_version` to `v1beta2`: it is ignored, so the write becomes unconditional.

Before and after, for a conditional REST write:

```text
Before (v1beta): PUT /v1beta/fileobject/by-address/s3%3A%2F%2Fassets%2Fcube.usda?previous_version=ENCODED_IDENTITY
After (v1beta2): PUT /v1beta2/fileobject/s3%3A%2F%2Fassets%2Fcube.usda?if_match_etag=%22ETAG_VALUE%22
```

| Operation | v1beta REST path | v1beta2 REST path |
| --- | --- | --- |
| Stat | `HEAD /v1beta/fileobject/by-address/{address}` | `HEAD /v1beta2/fileobject/{address}` |
| Read | `GET /v1beta/fileobject/by-address/{address}` | `GET /v1beta2/fileobject/{address}` |
| Write | `PUT /v1beta/fileobject/by-address/{address}` | `PUT /v1beta2/fileobject/{address}` |
| Delete | `DELETE /v1beta/fileobject/by-address/{address}` | `DELETE /v1beta2/fileobject/{address}` |
| Enumerate | `GET /v1beta/fileobject/data-objects/{address}` | `GET /v1beta2/fileobject/{address}/enumerate` |
| List folder | `GET /v1beta/filefolder/list/{folder}` | `GET /v1beta2/filefolder/{folder}/list` |
| Versions | `GET /v1beta/versioning/{address}/versions` | `GET /v1beta2/versioning/{address}/versions` |

The etag is reported in the `x-nvidia-omniverse-storage-etag` response header and sent back in the `if_match_etag` query parameter, quotes included. The [Storage API user manual](../../storage/api/docs/user_manual.md) describes `v1beta2` in full.

### Metadata API: regenerate v1beta clients

The `v1beta` contract files in 0.1.0 did not match what the Storage Service serves. Clients generated from them must be regenerated.

| Change | Before (0.1.0 files) | After (1.0.0 files) |
| --- | --- | --- |
| `ResourceLocation` field numbers | `folder_address = 2` | `resource_identity = 2` (deprecated), `folder_address = 3` |
| Get metadata in a batch | `POST /metadata/get` | `POST /metadata` |
| Update metadata in a batch | `POST /metadata` | `PUT /metadata` |

A client that still sends updates as `POST /metadata` reaches the batch read and updates nothing.

```proto
// Before: metadata/api/proto/nvidia/omniverse/metadata/v1beta/metadata.proto at v0.1.0
message ResourceLocation {
  oneof resource {
    string resource_address = 1;
    string folder_address = 2;
  }
}
```

```proto
// After: the same file at 1.0.0
message ResourceLocation {
  oneof resource {
    string resource_address = 1;
    ResourceIdentity resource_identity = 2 [deprecated = true];
    FolderAddress folder_address = 3;
  }
}
```

Metadata API `v1beta2` is new. It replaces identity-keyed locations with a plain or versioned `resource_address`, a `content_at_resource_address` (address plus etag) or a `folder_address`. The [Metadata implementation guide](../getting_started/metadata.md) shows both versions.

## Rollback

Roll a service back with `helm rollback` to the revision you recorded in [Before you begin](#before-you-begin), or through your GitOps source. A rollback does not undo data changes:

- The Storage Service PostgreSQL migration stays applied. Storage Service 1.2.5 reads it; earlier versions are not tested against it.
- Durable queues and RabbitMQ policies created by the new Event Consumer Service stay in the broker.
- Metadata written to versioned addresses after the upgrade is not visible to the older Storage Service.

## Upgrades from releases older than 0.1.0

If you run component versions older than the 0.1.0 snapshot, for example Storage Service 1.2.3 images from NGC or Event Consumer Service 1.10, read the per-component hazards in the [upgrades reference](../../skills/usd-content-workspace-expert/references/operate-upgrades.md) first. Those changes are already in 0.1.0 and are not repeated here. They include URL normalization on by default in the Storage Service, the durable-queue reset in Event Consumer Service 1.11.0, the Discovery catalog `v2beta`, and the Permission Service audience settings.

## Checklist

- [ ] Installed versions and values recorded, and databases, RabbitMQ and Valkey backed up.
- [ ] Valkey 9.0 or later, if the metadata L2 cache is on.
- [ ] Permission Service: `database.init.services` names valid; notifications enabled for multi-replica PostgreSQL.
- [ ] Storage Service: no blocking sessions on `metadata`; `config.resourceAttribution.enabled` decided.
- [ ] Notifications: `principalSource` set explicitly; Event Consumer upgrade steps done.
- [ ] Auto Discovery: watched namespaces exist, or `rbac.clusterWide: true`.
- [ ] Envoy auth extension image name updated.
- [ ] Metadata `v1beta` clients regenerated; Storage clients planned for `v1beta2`.
- [ ] Conformance suites and [connect-your-application checks](../getting_started/integrate.md) pass after the upgrade.
