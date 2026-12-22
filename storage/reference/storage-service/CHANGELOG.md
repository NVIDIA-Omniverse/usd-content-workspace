# Changelog

All notable changes to storage service will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Encode resource locations consistently in metadata API calls: a literal `+` no longer decodes to a space, only the version ID parameter makes a resource address versioned, and resource addresses without a path or with an empty version ID or etag are rejected.
- List an explicitly created empty S3 folder as empty instead of NOT_FOUND, also with the list cache on (storage-core 0.11.0-alpha.12).

### Changed

- Refuse to start when the access log is configured to capture a credential header, such as `Authorization`, so caller credentials never reach the logs.

## [1.2.6] - 2026-12-16

### Added

- Add an operation filter for access logs (`observability.logging.access.operations.include` and `exclude`) that keeps or drops calls by operation name and rejects unknown names at startup.
- Serve the v1beta2 fileobject, filefolder (incl. CreateFolder, GetFolderMode) and versioning APIs without resource identities; versioned addresses of migrated Nucleus checkpoints (including the new v1beta `VersionInfo.resource_address`) are reverse-mapped to their `?&N` form by version ID or etag; the v1alpha/v1beta resource identity surface and the metadata v1beta `resource_identity` arm are marked deprecated.
- Serve the Metadata API v1beta2 (1.0.0-beta.4) over gRPC and REST. During a rolling update, release 1.2.5 and this release read each other's metadata writes.
- Serve `ListRoutes` in capabilities v1beta (gRPC and `GET /v1beta/capabilities/routes`), advertising the same routes as v1alpha, filtered by permissions and extended by the url remapper's rewrite rules in the same way.
- With tracing enabled, continue the caller's W3C trace context and pass it on to the permission service and the notification service.
- Record the user ids of the creator and the last modifier of objects and folders as `created_by` and `modified_by`, with `modified_timestamp`, in the `system` metadata namespace when `config.resourceAttribution.enabled` is set; `created_timestamp` is now recorded only then (also on multipart and redirect upload completions); see the migration guide.

### Fixed

- Include path dependencies in the `/vendor.tar.bz2` license archive when the image is built from the usd-content-workspace repository root.
- Rebase the container on `nvcr.io/nvidia/distroless/cc:v4.2.6` (from `v4.2.1`, pinned by digest) to pick up the glibc (`libc6` 2.41-12+deb13u4 to 2.41-12+deb13u6), OpenSSL (`libssl3t64` and `openssl-provider-fips` 3.5.7-1~deb13u3 to 3.5.10-1~deb13u1) and zstd (`libzstd1` 1.5.7+dfsg-1 to 1.5.7+dfsg-1+deb13u1) security updates.
- Name REST batch metadata outcome members `success`/`error` as specified, instead of `Success`/`Error` (storage metadata v1alpha, Metadata API v1beta).
- Reverse-map a version to the migrated Nucleus checkpoint recorded with its version ID before an earlier checkpoint recorded by etag only that shares its etag.
- Settle stale Azure Service Bus blob notifications instead of leaving them to be redelivered.
- Serve v1alpha `GetOptimisticLockingSupport` (gRPC and REST).
- Serve v1alpha `GetNativeMetadataSupport` (gRPC and REST).
- Apply `httpProxy.streamTimeoutPolicy` to the streaming gRPC `List` of FileFolder v1alpha and v1beta.
- Fail v1alpha writes that carry a native metadata map (REST: `x-nvidia-omniverse-storage-native-metadata` header) with UNIMPLEMENTED (REST 501), reject `GetNativeMetadataSupport` on `?version-id=` and `?etag=` addresses as INVALID_ARGUMENT, and fail `fail_if_exists` redirect and multipart writes to existing objects with ALREADY_EXISTS (REST 409) before uploading.

### Changed

- Advertise `ListRoutes` routes as resolved by storage-core, with a configurable Azure Blob routes granularity.
- **Breaking:** the metadata L2 cache needs Valkey 9.0 or later, or Redis 8.4 or later.
- A resource address with `version-id` or `etag` in its query keeps metadata of its own and no longer reads what release 1.2.5 wrote through it.
- A v1alpha or v1beta checkpoint address `<path>?&N` read as a resource address no longer returns the metadata of `<path>`.
- Reject a metadata batch that has an invalid entry.
- Log the kind of each metadata resource location in the access log.
- Collapse nested url remapper routes into their outermost rule.
- On storage without versions, no longer report a v1beta2 `versioned_resource_address` (nor a `?&N` checkpoint address behind a url remapper alias) and leave v1beta `VersionInfo.resource_address` empty; an address in etag form that a client sends still pins reads and copy or move sources to that etag (storage-core 0.11.0-alpha.8).
- Publish storage events under every url remapper alias that maps back to the resource.
- Reuse prepared statements on each PostgreSQL connection and pipeline batch metadata updates and deletes, saving database round trips.
- Bundle Swagger UI 5.32.6; nullable `oneOf` schemas in the served OpenAPI documents now list `{"type": "null"}` last.

## [1.2.5] - 2026-11-12

### Added

- Add opt-in per-backend metadata namespace permissions (`config.metadata.<id>.namespacePermissionsEnabled` and `namespacePermissionsExemptNamespaces`), which additionally require the `MetadataNamespace` permission for every metadata get, update, delete and query.

### Fixed

- Update rustix to 1.1.6 for RUSTSEC-2026-0486.
- Rebase the container on `nvcr.io/nvidia/distroless/cc:v4.2.1` (from `v4.1.7`) to pick up the zlib security update (`zlib1g` 1:1.3.dfsg+really1.3.1-1+b1 to 1:1.3.dfsg+really1.3.1-1+deb13u1) for CVE-2026-85091 and CVE-2026-76844.
- Advertise the v1beta REST APIs in discovery and document every v1beta metadata REST operation in its OpenAPI spec.

### Changed

- Add the routing resource to access log request parameters and prefix operation names with their service.
- Advertise Azure Blob Storage routes per container rather than per storage account, in line with top-level addresses.
- Take storage-core from the internal Cargo registry instead of a git revision.
- Resolve the internal Cargo registry from its new sparse index, which requires a token (`cargo login`, or the optional `cargo_credentials` secret for image builds), and bump pulldown-cmark to 0.13.6 for RUSTSEC-2026-0433.

## [1.2.4] - 2026-10-27

### Fixed

- Fix inconsistencies between service configuration, Helm chart values and rendering, and configuration examples.
- Fix duplicate scheme separators in S3 and Azure Blob endpoint URLs generated by the Helm chart.
- Ensure consistent URI pattern handling across layers.
- Preserve percent-encoding of unsafe path characters after URL normalization.
- Handle S3 object deletion events with a missing ETag in the SQS subscriber.
- Strip the storage-core S3 test module from vendored sources before bundling the container's vendor archive to avoid malware scanner false positives.

### Changed

- Publish the GitHub snapshot as tested: content rewrites move into the source, the prepare script only repoints dependency sources, and new merge-request jobs build and test the published layout.
- Update storage-core to 0.11.0-alpha.3.
- UCC proxy TLS verification is now disabled only when `UCC_PROXY_SSL_VERIFYCERT` is set to `insecure`. The values `false` and `0` no longer disable it; deployments that use them to reach a proxy with a self-signed certificate must switch to `insecure`.
- Restore the header forwarding Helm setting to `observability.headers.forward`.
- Rebase the container on `nvcr.io/nvidia/distroless/cc:v4.1.5` (from `v4.1.4`) to pick up the OpenSSL security update (`libssl3t64` and `openssl-provider-fips` 3.5.7-1~deb13u2 to 3.5.7-1~deb13u3).
- Enable URL normalization by default. It changes which object some addresses resolve to; see `docs/helm/url-normalizer.rst` before upgrading, or set `config.urlNormalizer.enabled` to `false` to retain the previous behaviour.

### Added

- Add configurable REST and gRPC access logging.
- Reject invalid Azure Blob paths.
- Add retries for the permission client.
- Forward the incoming request headers listed in `observability.headers.forward` to the permission service.
- Expose the URL normalizer through the `config.urlNormalizer.enabled` chart value.

## [1.2.3] - 2026-09-28

### Added

- Serve the `IsReadOnly` and `IsVersioned` RPCs, with a per-endpoint `readOnly` setting.
- Allow deployments to opt out of serving the OpenAPI documents.
- expose the native metadata settings for the S3 and Azure Blob backends.
- Added the top-level `nvidia.omniverse.metadata.v1beta` Metadata API, served over gRPC and REST alongside the existing `nvidia.omniverse.storage.metadata.v1alpha` API and backed by the same metadata backend.

### Changed

- Updated `storage-core` and `storage-core-util` to 0.11.0-alpha.1, and `storage-core-protos` to 0.29.0-alpha.1.
- Decompose Helm chart parameter tables into individual parameter declarations in the documentation.
- Harden the Helm chart defaults: run the pod as non-root uid 1000, drop all container capabilities, and forbid privilege escalation.
- Rebase the container on `nvcr.io/nvidia/distroless/cc:v4.1.4` (from `v4.1.2`) to pick up libc6 security fixes.

### Fixed

- Restore the missing `httpProxy.tls.certManager` section in the Helm values file.

## [1.2.2] - 2026-09-09

### Added

- Add a separate setting for configuring timeout policy for the streamed HTTPProxy routes.
- Add documentation publishing in the `omniverse-docs`.
- Add probe configuration for the container.
- Add a separate gRPC probe service.
- Add advanced query limits for the PostgreSQL metadata backend.

### Fixed

- Helm chart: pass the configured write body and redirect size thresholds to the S3 and Azure Blob backends using their backend-specific configuration names.
- Restore the settings for the Client Credentials Service Identity in the Helm chart.

### Changed

- Consolidate the deployment documentation into one guide.
- Remove unused or deprecated properties settings from the helm chart. Add a migration guide.
- Increase the default timeout values for the HTTPProxy routes.
- Update the continuation token format for the PostgreSQL metadata backend for faster iteration.

## [1.2.1] - 2026-08-31

### Added

- Expose endpoint-specific versioning support configuration for S3 and Azure Blob backends.
- Record a `created_timestamp` metadata entry when a resource is first created via write / copy / move / create_folder, and best-effort remove it when the resource is deleted.
- Shared redis cache tier for the Metadata API.
- Filter `ListRoutes` and url-remapper aliases by the caller's permissions.

### Fixed

- Helm chart: an explicit `config.storage.azureBlob.poolMaxIdlePerHost: 0` now renders `pool_max_idle_per_host = 0` to disable idle-connection pooling (previously dropped as falsy); an unset value is still omitted.
- Authorize responses served from the workspace manifest cache, which previously bypassed permission checks.
- Fix an issue when URL remapper would fail a request with an unversioned resource address in the response.

### Changed

- Batch storage event consumption and notification publishing through `BatchPublishEvents`, with a configurable client-owned request size limit.
- `Copy` and `Move` across different storage backends now return `UNIMPLEMENTED` (REST 501) instead of `INVALID_ARGUMENT`.
- Updated `storage-core` to 0.10.0, `storage-core-util` to 0.10.0, and `storage-core-protos` to 0.28.2.
- Renamed the per-endpoint `enable_permissions` / `enablePermissions` option to `permissions_enabled` / `permissionsEnabled`.
- Discovery v2alpha now advertises the REST version mount base (`/v1alpha`) instead of embedding the resource name; clients combine it with the endpoint name and the group's OpenAPI paths.

## [1.2.0] - 2026-07-17

### Added

- Apply the Postgres metadata migrations from an init container before replicas start serving; the token provisioner runs as a native sidecar (Kubernetes 1.29+).
- Per-backend and per-alias flags to hide entries from `ListTopLevelAddresses` and `ListRoutes`.
- Add a per-endpoint `enable_permissions` flag to bypass the permission layer for public endpoints.
- Expose `allow_unconfigured_endpoints` for the S3 and Azure Blob backends; when disabled, the router rejects requests to unconfigured endpoints instead of forwarding them.
- Publish synthetic `dir_created` / `dir_deleted` events derived from file events, with a `[synthetic_dir_events]` config section gating the feature and its retry policy.
- Add limit clauses to the queries in the CosmosDB backend to reduce the query request unit consumption.
- Add an option to override the consistency level for individual CosmosDB operations.
- Add support for AKS Workload Identity and EKS IRSA credentials.
- Add support for a Postgres metadata backend.
- Add support for manifests.
- Add support for reading injected AWS/Azure client credentials.
- Optional shared Redis/Valkey L2 cache tier.
- Configurable metric-name prefix.
- Expose `pool_max_idle_per_host` for the Azure backend.
- Implement `UpdateMetadataBatch` (v1alpha).
- Add support for temporary client credentials to the Postgres metadata backend.
- Add support for multiple storage event subscribers of the same kind.
- Add resource identities in storage events.
- Resolve identities for deleted objects in Azure Blob storage events.
- URL remapper: optional synthetic-folder injection for mounted child rules (`config.urlRemapper.exposeChildRulesAsFolders`).
- Add access token file service identity provider.
- Uniform GRPC load balancer implementation.
- Add client-side load balancing for GRPC connections to the Notification Service.
- Add support for batch metadata operations.
- Add standardized `observability` block to the Helm chart for configuring OTEL metrics and tracing via OTLP/gRPC.
- Add support for ingress throttling and load shedding.
- Add a mechanism to apply database migrations in the Postgres metadata backend.
- Add page size and batch size limits in requests.
- Add support for namespaces in the Metadata API.
- Implement the discovery capabilities v2alpha `CapabilitiesService`.

### Fixed

- Suppress S3 and Azure Blob folder sentinel object events from event aggregation notifications.
- Log `NotFound` and `PermissionDenied` errors at `debug` level in the `TraceErrorService` middleware instead of `error`.
- Propagate W3C trace context in outbound gRPC calls to the permission service, so permission-check spans are visible in distributed traces.
- Set `OTEL_METRIC_EXPORT_INTERVAL` to 15 s in the Helm chart to fix missing histogram panels when using the OTLP metrics exporter.
- Default the permission service gRPC endpoint to `http://permission-service:3010` when `permissions.enabled` is true and no client endpoint is configured.
- Fix an issue where TCP connections could be exhausted under stress loads in the Cosmos DB client.
- Fix Helm smoke tests: REST Copy uses `/v1alpha/.../copy` instead of removed `/v1testcopy/...`.
- Fix an issue when URL normalization wasn't applied to resource URI hostnames in the Metadata API calls.
- Fix an issue when accessing remapped addresses without a metadata backend configured would result in an internal server error.
- Fix manifest overlay reads to remap backing-object identities and authorize them against the reader.

### Changed

- Requests to unconfigured S3 buckets and Azure storage accounts are now rejected at the routing layer.
- Update storage-core to version 0.8.2.
- `ListTopLevelAddresses` hides nested mount rules, surfacing only root URL-remapping rules (when `expose_child_rules_as_folders` is enabled).
- Replace queries to CosmosDB with point reads where possible.
- Replace monads with dyn wrappers when building the middleware stack where possible.
- Bump storage-core to 0.6.0.
- Add grouping by backend ID for the Cosmos DB, DynamoDB, and Postgres metadata metrics.
- Update storage-core to version 0.7.1.
- Update storage-core to version 0.7.2.
- Balance the gRPC permission client across all permission service pods via a DNS-discovered, per-request balanced channel with a configurable per-pod connection pool.
- Reduce the default AMQP message batching delay in the Azure Service Bus client.
- Remove support for S3, Azure Blob, and Azure Table metadata backends.
- Expose metadata cache as a separate layer.
- Move URI canonicalization in metadata calls in a separate layer.
- Update storage-core, storage-core-util, and storage-core-protos to versions 0.8.0, 0.8.0, and 0.28.1, respectively.
- Reduce the Metadata interface to batch operations.
- Disable DynamoDB and CosmosDB metadata backends until batch operations have been implemented for them.

## [1.1.1] - 2026-04-22

### Added

- Add metadata cache settings for the CosmosDB metadata backend in the Helm chart.
- Add documentation on deploying infrastructure and configuring the service.
- Add validation for Azure and S3 endpoint URLs in the service configuration.

### Changed

- Update the default configuration for CORS and HSTS in the HTTPProxy objects.
- Remove Azure Table metadata backend configuration from the Helm chart.
- Replace localstack with rustfs in CI, as the former is no longer available.
- Rename the environment variables used for passing startup parameters.
- Update storage-core to version 0.5.11.

## [1.1.0] - 2026-04-01

### Added

- Add a CosmosDB metadata backend.

### Changed

- Use the Resource URI hash as the partition key in the DyanamoDB metadata backend.

## [1.0.1] - 2026-03-25

### Changed

- Update the base image.

## [1.0.0] - 2026-03-23

### Changed

- Don't replace image.repository in Helm charts upon publishing.

## [0.7.27] - 2026-03-10

### Fixed

- Remove commonName from CertManager's Certificate Request.
- Fix inconsistent resource address encoding across storage event consumers.

## [0.7.26] - 2026-03-09

### Added

- Add client secret credential support to Azure Blob Metadata backend and Service Bus subscriber.

### Changed

- Extract credentials into a standalone configuration for Azure clients.

## [0.7.25] - 2026-03-09

### Changed

- Update storage-core to version 0.5.6.

## [0.7.24] - 2026-03-06

### Added

- Add values stub for Service Principal configuration.

### Changed

- Use manifests to store attributions metadata.

## [0.7.23] - 2026-03-03

### Changed

- Smoke tests: run as Job, delete Job after success; optional `tests.ttlSecondsAfterFinished` for log review.

## [0.7.22] - 2026-03-03

### Added

- Add metrics to the Permission Service client.

### Changed

- Removing Grafana dashboard object from the Helm chart.
- Change timeout configuration for streaming endpoints in the HTTPProxy.
- Remove dead code in the Permission Service client module.
- Update storage-core, storage-core-util, and storage-core-protos to versions 0.5.5, 0.5.5, and 0.25.4, respectively.

### Fixed

- Use consistent encoding for URL path segments in queries to the Permission Service.
- Fix an issue where the URL remapper failed to rewrite resource URLs if either of the path prefixes were encoded.

## [0.7.21] - 2026-02-26

### Fixed

- Smoke tests run via `helm test`.

## [0.7.20] - 2026-02-25

### Fixed

- Smoke test pod is not deleted when the test succeeds.

## [0.7.19] - 2026-02-24

### Changed

- Update the url remapper to work even if the metadata backend is not configured.
- Use consistent versioning for all artifacts and the repository.

### Fixed

- Fix a typo in the configmap template for the notification service credentials.

## [0.7.18] - 2026-02-23

### Added

- Support OTLP exporters for metrics, logs, and traces.
- Improved Helm tests.

## [0.7.17] - 2026-02-20

### Changed

- Improved list and list_stat permission filtering.
- Add support for annotiations to Kubernetes Service definitions.

## [0.7.16] - 2026-02-17

### Changed

- Smoke tests use ingress endpoints when ingress is enabled, in-cluster URLs otherwise.

## [0.7.15] - 2026-02-16

### Changed

- Switch to the localstack-s3 image in CI.
- Update storage-core, storage-core-util, and storage-core-protos to versions 0.5.4, 0.5.4, and 0.25.3, respectively.

## [0.7.14] - 2026-02-12

### Fixed

- Remove else-with construction from the helm chart templates.

## [0.7.13] - 2026-02-12

### Added

- Add configuration options to the helm chart to override the data source name and the dashboard instance selector.
- Add HTTProxy timeouts.

### Changed

- Update the grafana dashboards to reflect the changes to the metric names in the storage-core.

## [0.7.12] - 2026-02-12

### Fixed

- Fix smoke tests: set helm hook-delete-policy to `before-hook-creation` only so the smoke-test ConfigMap is not deleted when the test pod terminates.

## [0.7.11] - 2026-02-11

### Changed

- Replace the Microsoft Identity Platform configuration parameters in the Notification Service Client with provider-agnostic OAuth2 Client Credential settings.

### Fixed

- Fix smoke tests: add 'test' to helm.sh/hook annotation so ConfigMap is recreated.

## [0.7.10] - 2026-02-10

### Changed

- Update the service configuration to use the same credential settings for all AWS clients.

### Fixed

- Fix duplicate metrics names in the Azure Service Bus subscriber.
- Fixed a syntactical error in Helm Chart's httpProxy annotations processing.

## [0.7.9] - 2026-02-06

### Added

- Add authentication configuration to the HTTPProxy resource.
- Support AWS IRSA credentials in the SQS event subscriber.

### Fixed

- Add the missing `pod` label to the service metrics.

## [0.7.8] - 2026-02-05

### Changed

- Update the storage-core and storage-core-util to version 0.5.2.
- Update the smoke test image registry to the official NVIDIA Omniverse registry.

### Fixed

- Fix an issue in the SQS event subscriber when object keys would not be decoded before building a resource address.
- Add missing headers to the HTTPProxy CORS' configuration.

## [0.7.7] - 2026-02-03

### Added

- Add an in-memory cache for the DynamoDB metadata backend.
- Add smoke tests.

### Fixed

- Add missing methods to the HTTPProxy CORS' configuration.

## [0.7.6] - 2026-01-22

### Changed

- Update the storage-core, storage-core-protos, and storage-core-util to versions 0.4.4, 0.25.1, and 0.4.3, respectively.

## [0.7.5] - 2026-01-20

### Added

- Helm charts ingress changes
- Add an in-memory cache for the Azure Table metadata backend.

## [0.7.4] - 2026-01-15

### Added

- Fix an issue when top level addresses and routes were returned from the url remapper with a double trailing slash.

## [0.7.3] - 2026-01-15

### Added

- Add support for assuming a role through AWS STS after obtaining the s3 client credentials.

## [0.7.2] - 2026-01-14

### Changed

- Support configurable batch size when accessing Permission API.

## [0.7.1] - 2026-01-14

### Changed

- Prohibit the creation of URL remapper rules without a trailing slash in the path.
- Use batch operations when fetching checkpoint metadata, when possible.

### Fixed

- Fix an issue when root folder addresses would not be remapped if a trailing slash was missing from the request.
- Fix inconsistent resource uri encoding in DynamoDB.
- Reply with an HTTP 429/GRPC Unavailable status if the downstream metadata backend throttles a request.

## [0.7.0] - 2026-01-08

### Added

- Add the v1beta interface implementations for the FileObject, FileFolder, Versioning, and Capabilities APIs.
- Add support for the Azure Table metadata backend.
- Add support for the AWS DynamoDB metadata backend.

## [0.6.8] - 2025-12-15

### Fixed

- Fix the issue of URL remapping not working for resource URLs without an explicit path.

### Changed

- Update the storage-core dependency to version 0.4.1.

## [0.6.7] - 2025-12-11

### Added

- Update the storage-core dependency to version 0.3.5.
- Add support for service name override.

### Changed

- Use canonical names for kubernetes services.

## [0.6.6] - 2025-12-03

### Added

- Add SQS message metrics.
- Add extra SQS, Azure Service Bus, and Notification Service metrics.
- Add timeout settings for the Notification Service client.
- Update the storage-core dependency to version 0.3.3. Add support for the List Cache.

### Fixed

- Fix an issue when the Service Bus subscriber did not reconnect properly on messaging failures.

## [0.6.5] - 2025-11-18

### Fixed

- Replace the REST Service Bus client with an AMQP implementation.

## [0.6.4] - 2025-11-14

### Added

- Add credential-less operation support to the notification service client.

## [0.6.3] - 2025-11-13

### Added

- Add a conformance tests job in ci.
- Add permissions layer tests.
- Allow returning 'acl' key when requested all metadata keys (configurable).

## [0.6.2] - 2025-11-06

### Added

- Changed storage-core tp 0.3.1 and storage-core-protos to 0.24.0.
- Normalise encoding URLs for permission client in Rust Storage Service.
- Add missing Metadata API operation metrics.
- Update the grafana dashboard to include new metrics.
- Update the S3 Metadata backend to use ObjectDelete operation for deleting entries conditionally.
- Add support for checkpointed resource addresses in Stat, ReadFromAddress, and EnumerateVersions calls.

### Fixed

- Replace the legacy "everything" storage fixture with a configurable service launcher.
- Update the base image to version 3.2.1.

## [0.6.1] - 2025-10-13

### Added

- Add jobs for publishing artifacts in the storage-api-dev repository.

### Fixed

- Replace bitnami images in the ci pipelines with alternatives.

## [0.6.0] - 2025-10-08

### Added

- Port metadata backends to the layers architecture.
- Port url remapper.
- Add notification service client. Add SQS and Azure Service Bus event subscribers.
- Add cache invalidation upon receiving storage events.
- Add support for routing request to multiple backends in the same application.
- Add missing CI pipelines. Add helm charts.
- Add support for env variable interpolation in the configuration. Expose settings via the helm chart.
- Add an error tracing layer that prints detailed reports for api errors.
- Update notification service protocol files to version v1beta.
- Port Permissions.

### Fixed

- Fixed an issue when artifacts weren't published into the cesspool repository.
- Fixed an issue when the service would respond with an HTTP 5xx error when the Metadata API was called with invalid parameters.

## [0.5.1] - 2025-08-12

### Added

- Add support for Azure Blob storage notification subscriptions via the Azure Service Bus and publishing via the Notification Service.
- Add metrics for the Notification Service and the Azure Service Bus clients.
- Add support for write operations in the url remapper.
- Add support for AWS S3 notification subscriptions via AWS SQS.
- Add support for SBOM file generation through CI/CD gitlab component.
- NVCF workaround. Retry reading secrets file as there is an NVCF bug where the secrets file is not mounted before the container starts.

### Fixed

 - Fixed wrong "acl" fileld in metadata response.
 - Fixed implementation for get_actions function in the ActionMap.
 - Added safeguards for url parsing in Azure Storage Service. Now url hostnames must be in the form account.blob.core.windows.net, or be configured with a custom account name.
 - Fixed List/ListStat/EnumerateVersions to return OK for empty top level addresses instead of NOT_FOUND.
 - make operation, read, keepalive timeouts optional.

## [0.5.0] - 2025-07-02

### Added

- Implement artificial metadata key "acls" support (Rust).
- URL-encoding for resources passed from Storage to Permissions.
- Optimize the permission client by adding condition field in requests.
- Storage API Rust Service integration with Permission Service.
- Remove restore version.
- Add conformance tests to Rust Storage Service CI.
- Add S3 and Azure Blob backend implementations for Metadata API.
- Add missing version-id parameters to identities returned in Write calls. Ensure consistent etag quoting in identities.
- Add metadata backend metrics.
- Add nucleus url mapping layer.
- USD Content Cache (UCC) proxy support in S3/Azure via environment variales: UCC_PROXY, UCC_PROXY_SSL_VERIFYCERT, UCC_PROXY_SSL_VERIFYHOST.
- Update to Rust 1.88.0, update crates.

### Fixed

- Fixed Azure List/ListStat to return empty response when continue token is present.
- Fix REST EnumerateVersions function for non-existent addresses.
- Improved integration test process launching.

## [0.4.4] - 2025-05-19

### Added

- Update to Storage API 0.12.0.

## [0.4.3] - 2025-05-05

### Added

- Add in-memory cache for small objects.
- Add endpoint URL support for S3 compatible storage.
- Add cache invalidation on updates.
- Update to Storage API 0.11.0.
- Update crates.
- Update Docker base image to the hardened distroless/cc v3.1.8 base image.

### Fixed

- Fix reading 0 byte files in the REST API.

## [0.4.2] - 2025-04-24

### Added

- Update to Storage API 0.10.0.

### Fixed

- Fix serialization of ReadRedirectProperties for REST API.

## [0.4.1] - 2025-04-22

### Fixed

- Fix serialization of Metadata and ResourceIdentity for REST API.

## [0.4.0] - 2025-04-10

### Added

- Feature: add optional support for load shedding (reliable flowcontrol) for gRPC services.
- Add v1testroutes capabilities version.
- Add openapi.json and swagger-ui endpoints to REST API.

## [0.3.6] - 2025-03-26

### Added

- hash backend credentials with sha256 and log for debugging purposes.

## [0.3.5] - 2025-03-25

### Added

- Versioning API.
- Implemented delete folder for FileFolder Service.
- Update Rust Service to Storage API 0.9.0.
- Add timeouts for backend SDK operations: connect, read, operation.
- REST API implementation.
- CVE-2025-0395 libc buffer overflow in assert().
- Add cache control and tracing headers to all outgoing requests.
- Stat cache can now cache errors results and defaults to caching Not Found or Permission Denied errors.
- Add new option for controlling cache control headers on backend requests.

### Fixed

- Match header names case insensitive.
- Fix copy with versioned source.
- Use standard opentelemetry sampler environment variables. This removed the `OTEL_TRACING_SAMPLING_RATE` environment variable and uses the `OTEL_TRACES_SAMPLER` and `OTEL_TRACES_SAMPLE_ARG` variables instead.

## [0.3.4] - 2025-02-12

### Added

- Implemented Capabilities Service.
- add extra logging when upstream stat() returns successfully but does not have an etag.
- Implemented FileFolder Service.
- Initialize metrics with a value of 0 at startup.
- update to rust 1.84.0, crates, docker base image, add cargo deny to CI/CD.
- Support reading from versioned buckets/containers.
- Allow a secrets file without storage service secrets to be specified.
- Update error handling to include context (url) with each error message.

## [0.3.3] - 2024-12-09

### Added

- stat cache capacity now specified in bytes instead of number of entries.
- Add semaphore metrics for max waiters and min permits.
- Update to rust 1.83.0. Update crates.

## [0.3.2] - 2024-12-02

### Fixed

- Fixed printing ESS secrets to log.

## [0.3.1] - 2024-12-02

### Added

- Add conditional write/multipart upload support, now the S3 added support: https://aws.amazon.com/about-aws/whats-new/2024/11/amazon-s3-functionality-conditional-writes/
- Add pod name to metric labels.
- Update to version 0.8.0 of the storage protos.
- Fix for clippy warning in test code with rust v1.83.0.

## [0.3.0] - 2024-11-25

### Added

- Update to version 0.5.0 of the storage protos.
- Update to version 0.6.0 of the storage protos.
- Implement Rust Service "write" functionality.
- Azure Write implementation.
- Azure Delete implementation.
- Azure Copy implementation.
- Azure multi-configuration for container secrets.
- S3 Write, implementation.
- S3 Delete implementation.
- S3 Copy implementation.
- S3 multi-configuration for bucket secrets.
- integration tests for write operations.
- Adjust max concurrency default calculation based on content cache being present.
- Add metrics around the concurrency limits in the storage service.
- Integration tests for read-only functions.
- Add in memory stat cache.
- Updated metrics buckets.
- vendor all crates into container build for OSRB.
- Update to OSRB distroless container v3.1.3 to address CVE-2024-5535.
- Update stat cache settings to enable by default.
- Make presigned urls expiration time configurable.
- Normalized presigned urls expiration for content cache friendly URLs.
- [Storage Services Observability] Storage Service request/response to backend per function_id/instance [success/error].
- Update storage documentation to explain new bucket settings.
- [Storage Services Observability] Enhanced metrics for stat/read, tweak histogram bucket sizes on grafana.
- CDEVS-194: publish containers to MEGA.
- Updated README with configuration options.
- Remove dependency on AWS_REGION for s3 implementation. Region parsed from URL.
- Update to rust 1.82.0. Update crates.
- Make logging to stdout asynchronous.

### Fixed

- CVE-2024-6119 - https://security-tracker.debian.org/tracker/CVE-2024-6119
- Adjust the max concurrent requests to 30% of the max file descriptors allowed (rlimit nofile).
- Fix issue where certain clusters / container runtimes limited max open files to 1024, which
  during large scene loads, the number of sockets in use concurrently would go over that limit and the container
  would abort, causing client to get deadline_timeout errors from reconnecting.
- Change default address from `[::]` to `0.0.0.0` because IPv6 not enabled in all clusters.
- Fixed logging of AWS SDK errors and mapping to gRPC status codes.
- Adjusted stdout time format to match Thanos log scraper: `Time_Format %Y-%m-%dT%H:%M:%S.%L%z`

## [0.1.5] - 2024-08-28

### Changed

- Add s3 unittests, uses a public S3 test bucket.
- Add azure unittests, uses a public Azure test storage container.
- Switched to internal OSRB (Open Source Review Board) approved distroless container base images.

## [0.1.4] - 2024-08-21

### Added

- Remove dependency on nv.svc.facilities crate.
- Ability to read secrets from a JSON file.
- Output metrics from Tokio TaskMetrics.

## [0.1.3] - 2024-08-15

### Added

- Update to version 0.4.0 of the storage protos. There are no breaking changes with this update.
- Ability to configure the object size that read and read_from_address will return a redirect URL for.
- Improved Azure error handling for tracing.
- Update to rust 1.80.1, update crates.

## [0.1.2] - 2024-08-05

### Added

- Synchronize Cargo.toml version and CHANGELOG.md.
- Update to rust 1.80.0.
- Sampling of traces at an adjustable frequency.
- Additional labels for metrics and more accurate timing calculations.

### Fixed

- Removed iplocate crate due to bug and license issue, replaced with our own functionality.

## [0.1.1] - 2024-07-24

### Added

- Metrics and tracing for prometheus and opentelemetry.

## [0.1.0] - 2024-06-28

### Added

- Initial release based off the v0.1.0 storage API protocol buffers.
