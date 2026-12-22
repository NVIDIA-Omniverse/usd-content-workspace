# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.8.0-alpha.10]


### Changed

- Update Cargo.toml dependencies


## [0.8.0-alpha.9]


### Changed

- Update Cargo.toml dependencies


## [0.8.0-alpha.8]


### Fixed

- **fileobject:** serve v1alpha native metadata writes and support queries as specified


## [0.8.0-alpha.7]


### Fixed

- move to utoipa 6 and utoipa-swagger-ui 10.0.2 to drop zip 3.0.0
- **Breaking: public utoipa types are now utoipa 6.** `OpenAPI::new` takes a utoipa 6 `utoipa::openapi::OpenApi`, so consumers that build their OpenAPI documents with utoipa 5 must move to utoipa 6. The Swagger UI mount now comes from utoipa-swagger-ui 10.0.2, which embeds its assets in every build profile.


## [0.8.0-alpha.6]


### Changed

- Updated the following local packages: storage-core-protos, storage-core-util


## [0.8.0-alpha.5]


### Added

- **capabilities:** serve ListRoutes in capabilities v1beta
- v1beta2 REST: /<api>/{address}/<sub-operation> routes, query conditions, own etag header
- name the v1beta2 operations plainly and serve v1beta2 CreateFolder
- remove the resource identity from v1beta2
- **rest:** Forward request extensions in the v1beta2 handlers
- Serve filefolder v1beta2 with address and etag on ListStat entries
- Serve fileobject and versioning v1beta2 alongside v1alpha and v1beta
- **fileobject:** v1beta2 Copy and Move take an optional `if_match_source_etag`; when it is omitted they use the current source
- **fileobject:** Complete v1 REST surface + integration tests
- **fileobject:** V1 ResourceIdentity retirement — address+etag, if_match, CopyFromAddress/MoveFromAddress


### Changed

- Storage trait implementations now receive the incoming HTTP request extensions for REST calls.
- Reconcile address operations with trunk after rebase
- Follow storage-protos' if_match_ rename and destination_precondition oneof
- Drop the redundant -from-address suffix from the copy route
- Actually populate the plain/versioned address split
- Align the fileobject v1alpha surface with storage-protos
- V1 ResourceIdentity retirement — proto surface + address/etag plumbing


### Fixed

- **api-services:** Reject a v1beta2 gRPC FileFolder request without folder
- **api-services:** Document the served v1beta2 REST paths
- **rest:** Percent-encode % in v1beta2 address headers
- Align manifest validators and conditional REST semantics
- **v1alpha:** Preserve REST resource validators and test address operations
- **rest:** Plumb if_match_etag and emit resource_address/etag headers
- **api-services:** Remove duplicated #![allow(deprecated)] inner attributes


## [0.8.0-alpha.2]

### Changed

- File-object writes truncate bodies to `data_object_size` and reject shorter bodies, preventing resource exhaustion from oversized requests.
- The `IsVersioned` handlers pass the whole request, extensions included, to `Versioning::is_versioned`


## [0.8.0-alpha.1]

### Added

- route and serve the `IsReadOnly` and `IsVersioned` capability RPCs over gRPC and REST
- `RestIngress::without_swagger_ui()` to stop serving the API documentation


### Changed

- **Breaking: `ServiceInfoProvider::service_info` returns `Option<ServiceInfo>` and `list_in_services` is removed.** Implementors that are not part of the storage capability surface return `None`; the previous contract forced every service to supply a `ServiceInfo` it had no sane default for
- The `IsVersioned` handlers forward the caller's request metadata, so the manifest layer's cold-cache read carries the caller's credentials instead of being issued bare


## [0.7.0]


### Changed

- Update packages


### Fixed

- canonicalize resource identity URL paths


## [0.6.5]


### Added

- Let services opt out of the storage capabilities ListServices


## [0.6.4]


### Added

- FAILED_PRECONDITION for EnumerateVersions when versioning is configured off


## [0.6.3]


### Changed

- Updated the following local packages: storage-core-util


## [0.6.2]


### Added

- `Versioning::is_versioning_enabled(top_level_address) -> Result<bool>` trait method (v1alpha and v1beta) exposing a versioning-capability probe to callers such as storage-service.


### Changed

- Update LICENSE to Apache 2.0 and copyrights in preparation for github


## [0.6.1]


### Changed

- Updated the following local packages: storage-core-util


## [0.6.0]


### Added

- update storage protos to 0.28.0
- Add production boxed builders and shared metrics state


## [0.5.7]


### Added

- implement second layer cache using redis/valkey
- Add metadata api trait, implementations, and cache


### Changed

- Fix ServiceBuilder documentation about layer ordering


## [0.5.6]


### Changed

- Update crates
- Clean up misleading and unhelpful log messages


## [0.5.5]


### Added

- add structured error details for gRPC and REST
- Logging improvements based on Omniverse Logging SRD


### Changed

- Migrate all tracing macros to rate-limited variants


## [0.5.4]


### Changed

- Add update rust crates skill


## [0.5.3]


### Changed

- Update crates. update dev/debugging build profiles to try and reduce build/link times


## [0.5.2]


### Fixed

- Add missing serde feature to Url crate dependency


## [0.5.1]


### Added

- add cloudfront support to s3 backend.


### Fixed

- mask sensitive gRPC headers in debug output.


## [0.5.0]


### Added

- Change observability stack to OpenTelemetry


### Changed

- Convert cargo test to nextest, shard over multiple gitlab runners


## [0.4.2]


### Added

- Add source_location to all errors


## [0.4.1] - 2026-01-14

### Added
- AWS AssumeRole / STS / IRSA support for S3 backend.

## [0.3.2] - 2025-12-01

### Added
- List cache layer. Replaces stat cache layer, caching results for stat(), list(), and list_stat().
- Updated storage-core-protos to 0.25.0

### Fixed
- Fixed the CreateFolder REST function to return a 409 error when a file already exists at the folder address.

## [0.3.1] - 2025-10-24

### Added
- Updated storage-core-protos to 0.24.0

## [0.3.0] - 2025-10-21

### Added
- Added a serve_with_incoming method to GrpcIngress and RestIngress.
- Update to storage-protos 0.23.0. This added v1beta versions of all services.

## [0.2.4] - 2025-09-10

### Added

- Refactored test code to use the new storage-core-test crate.
- Implement `list_services` in the StorageService builder itself using the dynamic set of services registered with it.
- Updated storage-core-protos to 0.2.1

### Fixed

- Update crates.

## [0.2.3] - 2025-08-25

### Fixed
- Made logging consistent in all GRPC and REST ingress functions to log the error code, the context, and the error message.


## [0.2.2] - 2025-08-21

### Fixed
- Fixed all GRPC functions that return a stream to ensure that all traces in the stream occur in the correct span.

## [0.2.1] - 2025-08-19

### Fixed
- Added health check to grpc server.
