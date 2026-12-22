# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.29.0-alpha.9]


### Changed

- Update Cargo.toml dependencies


## [0.29.0-alpha.8]


### Changed

- Update Cargo.toml dependencies


## [0.29.0-alpha.7]


### Changed

- Update Cargo.toml dependencies


## [0.29.0-alpha.6]


### Fixed

- move to utoipa 6 and utoipa-swagger-ui 10.0.2 to drop zip 3.0.0
- **Breaking: public utoipa types are now utoipa 6.** The generated types derive utoipa 6 `ToSchema`, so consumers that reference them from their own utoipa `OpenApi` documents must move to utoipa 6.


## [0.29.0-alpha.5]


### Added

- restore v1beta VersionInfo.resource_address and etag pinning for reads and copy/move sources


## [0.29.0-alpha.4]


### Added

- **capabilities:** serve ListRoutes in capabilities v1beta
- v1beta2 REST: /<api>/{address}/<sub-operation> routes, query conditions, own etag header
- name the v1beta2 operations plainly and serve v1beta2 CreateFolder
- remove the resource identity from v1beta2
- Serve filefolder v1beta2 with address and etag on ListStat entries
- Serve fileobject and versioning v1beta2 alongside v1alpha and v1beta
- **fileobject:** v1beta2 Copy and Move take an optional `if_match_source_etag`; when it is omitted they use the current source
- **fileobject:** Complete v1 REST surface + integration tests


### Changed

- Follow storage-protos' if_match_ rename and destination_precondition oneof
- Align the fileobject v1alpha surface with storage-protos
- V1 ResourceIdentity retirement — proto surface + address/etag plumbing
- Read CI test bucket names from the environment, drop ticket keys from comments


### Documentation

- vendor note points at the storage-protos !296 merge
- **protos:** Record the final storage-protos !296 commit for the v1beta2 protos


### Fixed

- Align manifest validators and conditional REST semantics
- Conform is_versioned to the storage trait convention and enforce it


## [0.29.0-alpha.1]

### Added

- `FileObject.IsReadOnly` (v1alpha) and `Versioning.IsVersioned` (v1alpha) capability RPCs
- native metadata fields on the `FileObject` stat, read and write messages

### Changed

- The vendored `storage-protos` tree carries these RPCs ahead of the upstream release; `proto/storage-protos/VERSION` records the local patch and the re-vendor checklist


## [0.28.2]


### Changed

- Update packages


## [0.28.1]


### Changed

- Update LICENSE to Apache 2.0 and copyrights in preparation for github


## [0.28.0]


### Added

- update storage protos to 0.28.0


## [0.25.6]


### Added

- implement second layer cache using redis/valkey
- Add metadata api trait, implementations, and cache


## [0.25.5]


### Added

- Add S3 rate-limit metrics via SDK interceptor


## [0.25.4]


### Changed

- Update crates. update dev/debugging build profiles to try and reduce build/link times


## [0.25.3]


### Added

- add cloudfront support to s3 backend.


## [0.25.2]


### Changed

- Update all dependencies to the latest versions


## [0.25.1]


### Added

- Add Manifest Layer


## [0.25.0]

### Added

- Update to storage-protos 0.25.0. This comes with fixes to the conformance tests.

## [0.24.0] - 2025-10-24

### Added

- Update to storage-protos 0.24.0. This changed the string representation of the FolderMode enum in the GetFolderModeResponse.

## [0.23.0] - 2025-10-21

### Added

- Update to storage-protos 0.23.0

## [0.2.1] - 2025-09-02

### Fixed

- Update crates.
