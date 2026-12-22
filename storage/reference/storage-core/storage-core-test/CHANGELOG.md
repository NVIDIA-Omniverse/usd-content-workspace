# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.9.0-alpha.7]


### Changed

- Updated the following local packages: storage-core-builder, storage-core, storage-core-util


## [0.9.0-alpha.6]


### Changed

- Updated the following local packages: storage-core-builder, storage-core, storage-core-util


## [0.9.0-alpha.5]


### Changed

- Updated the following local packages: storage-core-util, storage-core-builder, storage-core


## [0.9.0-alpha.4]


### Changed

- Updated the following local packages: storage-core-builder, storage-core, storage-core-util


## [0.9.0-alpha.3]


### Added

- restore v1beta VersionInfo.resource_address and etag pinning for reads and copy/move sources


## [0.9.0-alpha.2]


### Added

- **capabilities:** serve ListRoutes in capabilities v1beta
- v1beta2 REST: /<api>/{address}/<sub-operation> routes, query conditions, own etag header
- name the v1beta2 operations plainly and serve v1beta2 CreateFolder
- remove the resource identity from v1beta2
- Serve filefolder v1beta2 with address and etag on ListStat entries
- Serve fileobject and versioning v1beta2 alongside v1alpha and v1beta
- **fileobject:** v1beta2 Copy and Move take an optional `if_match_source_etag`; when it is omitted they use the current source
- **fileobject:** Complete v1 REST surface + integration tests
- **fileobject:** V1 ResourceIdentity retirement — address+etag, if_match, CopyFromAddress/MoveFromAddress


### Changed

- Use uris for list cache continuation handles
- Follow storage-protos' if_match_ rename and destination_precondition oneof
- Drop the redundant -from-address suffix from the copy route
- Read the standard ETag header in the REST test client
- Align the fileobject v1alpha surface with storage-protos


### Fixed

- **metrics:** Raise the per-stream cardinality limit above the OpenTelemetry default
- **v1alpha:** Preserve REST resource validators and test address operations
- **rest:** Plumb if_match_etag and emit resource_address/etag headers


## [0.9.0-alpha.1]

### Added

- gRPC and REST test clients for the `IsReadOnly` and `IsVersioned` capability RPCs


## [0.8.0]


### Changed

- Update packages


### Fixed

- canonicalize resource identity URL paths


## [0.7.3]


### Changed

- Updated the following local packages: storage-core-util, storage-core-builder, storage-core


## [0.7.2]


### Added

- FAILED_PRECONDITION for EnumerateVersions when versioning is configured off


## [0.7.1]


### Changed

- Updated the following local packages: storage-core-util, storage-core, storage-core-builder


## [0.7.0]


### Added

- workspace manifest overlay (.wkspc/.manifest)


### Changed

- Update LICENSE to Apache 2.0 and copyrights in preparation for github


## [0.6.2]


### Changed

- Updated the following local packages: storage-core-util, storage-core, storage-core-builder


## [0.6.1]


### Changed

- Updated the following local packages: storage-core


## [0.6.0]


### Added

- update storage protos to 0.28.0
- Consistent Resource IDs


## [0.5.13]


### Added

- implement second layer cache using redis/valkey
- Add metadata api trait, implementations, and cache


## [0.5.12]


### Changed

- Updated the following local packages: storage-core


## [0.5.11]


### Changed

- Update crates


## [0.5.10]


### Added

- Logging improvements based on Omniverse Logging SRD


## [0.5.9]


### Changed

- Updated the following local packages: storage-core


## [0.5.8]


### Changed

- Add update rust crates skill


## [0.5.7]


### Changed

- Updated the following local packages: storage-core


## [0.5.6]


### Changed

- Updated the following local packages: storage-core


## [0.5.5]


### Changed

- Update crates. update dev/debugging build profiles to try and reduce build/link times


## [0.5.4]


### Fixed

- Add missing serde feature to Url crate dependency


## [0.5.3]


### Added

- add cloudfront support to s3 backend.


### Fixed

- mask sensitive gRPC headers in debug output.


## [0.5.2]


### Changed

- Updated the following local packages: storage-core-util, storage-core


## [0.5.1]


### Changed

- Updated the following local packages: storage-core-util, storage-core


## [0.5.0]


### Added

- Change observability stack to OpenTelemetry


## [0.4.2]


### Changed

- Updated the following local packages: storage-core-builder, storage-core-util, storage-core


## [0.4.1] - 2026-01-14

### Added
- AWS AssumeRole / STS / IRSA support for S3 backend.

## [0.3.3] - 2025-12-01

### Added
- List cache layer. Replaces stat cache layer, caching results for stat(), list(), and list_stat().
- Updated storage-core to 0.3.3
- Updated storage-core-builder to 0.3.2
- Updated storage-core-util to 0.3.2

## [0.3.2] - 2025-11-04

### Added
- Updated storage-core to 0.3.2

## [0.3.1] - 2025-10-24

### Added
- Updated storage-core to 0.3.1
- Updated storage-core-builder to 0.3.1
- Updated storage-core-util to 0.3.1

## [0.3.0] - 2025-10-21

### Added
- Added a new `StorageServiceRunner` helper to launch a storage service in a new thread and provide clients attached to it.
- Now uses the exported types from `storage-core` instead of the types directly from `storage-core-protos`.
- Update to storage-protos 0.23.0. This added v1beta versions of all services.

## [0.2.4] - 2025-09-10

### Added
- Initial Release. Refactored from storage-core to be a standalone crate.
- Updated storage-core-protos to 0.2.1
