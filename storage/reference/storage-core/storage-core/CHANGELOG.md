# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.11.0-alpha.12]


### Fixed

- **filefolder:** List an explicitly created empty S3 folder as empty, not NOT_FOUND


## [0.11.0-alpha.11]


### Fixed

- **fileobject:** answer ALREADY_EXISTS for fail_if_exists redirect and multipart writes


## [0.11.0-alpha.10]


### Added

- **capabilities:** The Azure backend can expose storage containers as individual ListRoutes entries (`https://<account>.blob.core.windows.net/<container>/**`) instead of one route per storage account, enabled per account with `ROUTES_GRANULARITY = "container"` in the secrets


### Fixed

- **fileobject:** serve v1alpha native metadata writes and support queries as specified


## [0.11.0-alpha.9]


### Changed

- Update Cargo.toml dependencies
- **Breaking: re-exported utoipa types are now utoipa 6.** `storage_core::ingress::OpenAPI` and `ToRestService` come from storage-core-builder 0.8.0-alpha.7, so `OpenAPI::new` takes a utoipa 6 `utoipa::openapi::OpenApi`. Services that build their OpenAPI documents with utoipa 5 must move to utoipa 6.


## [0.11.0-alpha.8]


### Added

- restore v1beta VersionInfo.resource_address and etag pinning for reads and copy/move sources


## [0.11.0-alpha.7]


### Added

- **capabilities:** serve ListRoutes in capabilities v1beta
- name the v1beta2 operations plainly and serve v1beta2 CreateFolder
- remove the resource identity from v1beta2
- Serve filefolder v1beta2 with address and etag on ListStat entries
- Serve fileobject and versioning v1beta2 alongside v1alpha and v1beta
- **fileobject:** v1beta2 Copy and Move take an optional `if_match_source_etag`; when it is omitted they use the current source
- **fileobject:** V1 ResourceIdentity retirement — address+etag, if_match, CopyFromAddress/MoveFromAddress


### Changed

- Use uris for list cache continuation handles
- Bump hickory 0.26 to 0.26.3 and ignore unreachable hickory 0.25 advisories
- Reconcile address operations with trunk after rebase
- Simplify forwarding header test recorder
- Forward address copy and move through storage layers
- Preserve address validators across storage layers
- Follow storage-protos' if_match_ rename and destination_precondition oneof
- Persist the versioned address through the caches
- Actually populate the plain/versioned address split
- Align the fileobject v1alpha surface with storage-protos
- V1 ResourceIdentity retirement — proto surface + address/etag plumbing


### Fixed

- list cache: paginated List and ListStat no longer skip or repeat entries when the folder changes between pages
- **manifest:** Reject a v1beta2 Read or Copy of an entry without an ETag
- **list_cache:** Cache v1beta2 folder listings apart from v1alpha and v1beta
- **manifest:** Compare and forward v1beta2 entry etags in the quoted form Stat reports
- **manifest:** Validate a conditional v1beta2 entry read against the backing object
- **fileobject:** Keep the version-id in a v1beta2 conditional read's resource_identity
- **cache:** Invalidate after a partially successful v1beta2 move
- **fileobject:** Compare if_match_etag before a v1beta2 conditional read or write
- **list_cache:** Keep a cached entry's own address in v1beta2 ListStat
- **manifest:** Copy a v1beta2 manifest entry through inner after resolver authorization
- **s3:** Compare destination previous version under the resolved addressing style
- **manifest:** Copy a manifest entry through the resolver
- **manifest:** Report backing validators in v1alpha Enumerate and EnumerateVersions
- Omit immutable S3 addresses for null versions
- Align manifest validators and conditional REST semantics
- **fileobject:** CopyFromAddress stats source for etag (Azure); gate conditional tests on capability
- **fileobject:** CopyFromAddress source must not require an etag
- **s3:** Use Option::map instead of manual match in copy/move_from_address
- **fileobject:** Reject if_match_etag + previous_version set together
- **cache:** Invalidate on copy_from_address/move_from_address in stat/list/manifest caches


### Performance

- **fileobject:** Stat before a conditional write only when it is presigned


## [0.11.0-alpha.3]

### Changed

- **Breaking (configuration): the S3 and Azure backends keep TLS certificate and hostname verification on for the UCC proxy unless `UCC_PROXY_SSL_VERIFYCERT` is exactly `insecure`.** `false` and `0` used to turn it off; they now keep it on and log a warning. Deployments that reach a proxy with a self-signed certificate through `false` or `0` must switch to `insecure`


## [0.11.0-alpha.2]

### Changed

- **Breaking: `Versioning::is_versioned` takes the whole `Request<IsVersionedRequest>`**, like every other storage trait method, so the caller's metadata and layer extensions reach every layer and the backend; the manifest layer's cold `.manifest` read now carries the caller's metadata and tracing headers. The v1beta method, which no handler reached, is removed
- In strict mode (`allow_unconfigured_endpoints = false`), `IsVersioned` rejects an endpoint with no secrets entry and no backend-wide `versioning_enabled` with `NOT_FOUND`, as `IsReadOnly` does


## [0.11.0-alpha.1]

### Added

- expose native metadata through `FileObject`: `native_metadata` on stat/read/write, the `native_metadata_enabled` and `native_metadata_list_fanout_enabled` backend settings, and a startup consistency check between them and the caching layers
- `FileObject.IsReadOnly` and `Versioning.IsVersioned` capability RPCs, resolved from configuration with no backend call
- A per-endpoint `read_only` override (`READ_ONLY` secrets entry, backend-wide `s3.read_only` / `azure.read_only`, and an S3-only `READ_ONLY` environment fallback for unconfigured endpoints)


### Changed

- **`ServiceInfoProvider::service_info` now returns `Option<ServiceInfo>` and `list_in_services` is gone.** A service that is not part of the storage capability surface returns `None` instead of inventing an entry
- `IsReadOnly` and `IsVersioned` reject endpoints that strict mode (`allow_unconfigured_endpoints = false`) refuses to serve, rather than reporting a state for an address no operation can use
- `VERSIONING_ENABLED` is now honoured by the versioning resolver; previously it was parsed into the client but never reflected in the answer


### Security

- Deployments can opt out of serving the API documentation (`without_swagger_ui()`); this removes every `openapi.json` as well as the Swagger UI, since a machine-readable schema enumerates the API surface just as well
- Update `h2` to 0.4.19 on the request-serving path (RUSTSEC-2026-0258)


## [0.10.0]


### Changed

- Update packages
- Manifest layer resolver: second downstream service for the manifest layer's own internal reads
- Relicense to Apache-2.0


### Fixed

- canonicalize resource identity URL paths


## [0.9.0]


### Added

- Let services opt out of the storage capabilities ListServices


### Changed

- **small-object-cache:** Replace replay coalescing with moka single-flight


### Fixed

- Do not cache Absent manifest state
- Respect CacheControl::NoCache in list cache FileObject stat/read


## [0.8.2]


### Added

- FAILED_PRECONDITION for EnumerateVersions when versioning is configured off


## [0.8.1]


### Fixed

- block access to unconfigured S3/Azure endpoints


## [0.8.0]


### Added

- workspace manifest overlay (.wkspc/.manifest)
- `Versioning::is_versioning_enabled(top_level_address)` capability (v1alpha and v1beta) that reports whether a bucket/account has versioning enabled, answered from the operator-specified configuration: a per-endpoint `VERSIONING_ENABLED` secrets entry, falling back to the backend-wide `s3.versioning_enabled` / `azure.versioning_enabled` config (unset means enabled; no backend call, no runtime detection); manifest-backed workspace entries report enabled regardless of the physical backend.


### Changed

- Update LICENSE to Apache 2.0 and copyrights in preparation for github
- Refactor tests to use use nextest profiles


### Fixed

- Pool Redis L2 connections and raise default command timeout
- Preserve trailing whitespace in object names


## [0.7.2]


### Fixed

- replace mpsc-channel streaming with lazy async_stream BoxStreams to bound memory
- Clean up small_object_cache in-flight entry on terminal stream events
- Latch ListObjectVersions 403/AccessDenied per Client
- Short-circuit `EnumerateVersions` with `FAILED_PRECONDITION` / HTTP 412 when the operator configures versioning off for the endpoint (per-endpoint `VERSIONING_ENABLED` secrets entry, falling back to the backend-wide `s3.versioning_enabled` / `azure.versioning_enabled` config), avoiding confusing 403 errors from S3 on non-versioned buckets. Versioning state is specified manually — there is no runtime detection; unconfigured means versioning is treated as enabled (the legacy behavior).


## [0.7.1]


### Fixed

- strip query parameters from resource addresses when looking up address in list cache


## [0.7.0]


### Added

- update storage protos to 0.28.0
- Add production boxed builders and shared metrics state
- Consistent Resource IDs


### Fixed

- Validate Azure container names before slicing
- Fix The L2 cache changes can serve stale data after prefix invalidations and can leave local stale entries


## [0.6.0]


### Added

- implement second layer cache using redis/valkey
- cancel tasks
- Add configurable metric prefix
- Add metadata api trait, implementations, and cache


### Fixed

- Make azure pool_max_idle_per_host configurable


## [0.5.12]


### Added

- pass explicit credentials in secrets


## [0.5.11]


### Changed

- Update crates
- Clean up misleading and unhelpful log messages
- Remove unicode normalization
- Cargo deny fix for https://rustsec.org/advisories/RUSTSEC-2026-0098


## [0.5.10]


### Added

- add structured error details for gRPC and REST
- secrets hot-reload via file polling
- Add env var-based HTTP headers to AdditionalHeaders layer
- Add S3 rate-limit metrics via SDK interceptor
- Logging improvements based on Omniverse Logging SRD


### Changed

- Migrate all tracing macros to rate-limited variants


### Fixed

- missed url encoding for copy/move with s3 backend


## [0.5.9]


### Fixed

- Add protocol to routes returned from Azure backend
- write() should invalidate entire path in list-cache, not just the parent


## [0.5.8]


### Changed

- Add update rust crates skill


### Fixed

- Validate object keys prior to performing backend requests
- Update rustls-webpki to address RUSTSEC-2026-0049


## [0.5.7]


### Added

- add support for listroutes with GCP endpoints, legacy S3 urls, and azure custom domains


## [0.5.6]


### Added

- Add Service Principal auth to Azure backend
- support older deprecated S3 urls <bucket>.s3-<region>.amazonaws.com


### Fixed

- do not drop https:// scheme from S3 presigned urls when the UCC_PROXY is configured


## [0.5.5]


### Added

- add nginx cache to integration tests


### Changed

- Update crates. update dev/debugging build profiles to try and reduce build/link times


### Fixed

- Only rewrite CDN urls for presigned urls. do not force small objects to be redirects
- add read_versions_cdn() integration tests for S3/Azure for reading versioned files from CDN (CloudFront/FrontDoor)
- allow invalid self-signed SSL certs
- preserve any query parameters when rewriting cloudfront urls
- url encode resource addresses in responses from list cache


## [0.5.4]


### Fixed

- Add missing serde feature to Url crate dependency


## [0.5.3]


### Added

- add cloudfront support to s3 backend.
- Allow using Azure FrontDoor for reads


### Changed

- Add example grafana dashboard and traffic generator example


### Fixed

- mask sensitive gRPC headers in debug output.


## [0.5.2]


### Changed

- Updated the following local packages: storage-core-util


## [0.5.1]


### Changed

- Updated the following local packages: storage-core-util


## [0.5.0]


### Added

- Change observability stack to OpenTelemetry


### Changed

- Update all dependencies to the latest versions


## [0.4.4]


### Added

- Add source_location to all errors
- Add Manifest Layer


## [0.4.3] - 2026-01-14

### Added
- AWS AssumeRole / STS / IRSA support for S3 backend.

## [0.4.2] - 2025-12-12

### Fixed
- list and stat caches read_from_address() should skip performing stat() if item is already cached in the request extensions.

## [0.4.1] - 2025-12-11

### Fixed
- Configuration timeouts.keepalive is now optional.

## [0.4.0]

### Added
- Enable HTTP/2 feature for UCC_PROXY.
- Add retry policy configuration to backends. Increase retry defaults for UCC_PROXY.

## [0.3.5] - 2025-12-04

### Added
- invalidate_cache_entry_by_object_url() method for other layers to be able to invalidate cache entry.

## [0.3.4] - 2025-12-03

### Fixed
- Revert changes that removed version id from write, copy, move results.

## [0.3.3] - 2025-12-01

### Addded
- List cache layer. Replaces stat cache layer, caching results for stat(), list(), and list_stat().
- Updated storage-core-builder to 0.3.2
- Updated storage-core-util to 0.3.2
- Updated storage-core-protos to 0.25.0

### Fixed
- Various fixes to match the expected behavior of the conformance tests.

## [0.3.2] - 2025-11-04

### Added
- Conditional copy support for S3.

### Fixed
- EnumerateVersions now only returns versions for the exact object key provided in the request.
- Made Metrics util module public.

## [0.3.1] - 2025-10-22

### Added
- Updated storage-core-builder to 0.3.1
- Updated storage-core-util to 0.3.1
- Updated storage-core-protos to 0.24.0

### Fixed
- Made S3 and Azure modules public.

## [0.3.0] - 2025-10-21

### Added
- Added a serve_with_incoming method to the StorageService; integration tests moved to storage-core-integration-tests crate.
- Update to storage-protos 0.23.0. This added v1beta versions of all services.
- Return Versioned Resource Addresses from EnumerateVersions.

## [0.2.4] - 2025-09-10

### Added
- Improved Config and Secrets handling and documentation.
- Implement `list_services` in the StorageService builder itself using the dynamic set of services registered with it.
- Updated storage-core-builder to 0.2.4
- Updated storage-core-util to 0.2.4
- Updated storage-core-protos to 0.2.1

### Fixed
- regression. do not require content-length in resource ids. some resource ids may only have etags.
- Update crates.

## [0.2.3] - 2025-08-25

### Added
- Updated storage-core-builder to 0.2.3
- Updated storage-core-util to 0.2.3

## [0.2.2] - 2025-08-21

### Added
- Switched to using the `Semaphore` from `storage-core-util` for the egress throttle to enable metrics.
- Updated storage-core-builder to 0.2.2
- Updated storage-core-util to 0.2.2

## [0.2.1] - 2025-08-19

### Added
- Made layer and backend fields public to allow external code to access them if they implement additional traits for them.
- Updated storage-core-builder to 0.2.1
- Updated storage-core-util to 0.2.1
