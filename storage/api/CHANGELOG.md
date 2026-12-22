# 1.0.0-beta.11

* [examples] (breaking) The Python client examples work against the local filesystem service example and exit with 1 when a call fails. Every REST example takes the API root as an optional `--server-address` (default `<TEST_STORAGE_API_REST_ENDPOINT>/v1alpha`), so `rest_download.py` and `rest_delete.py` no longer take the fileobject service URL as a positional argument. `grpc_download.py` without `--download-preference` lets the service choose how the data is returned, instead of asking for the body.
* [examples] New `examples/python_client/README.md` describes how to run the examples, and `examples/python_client/run_examples.sh` runs every example end to end against a running service over REST and gRPC, and exits non-zero when a step fails.

# 1.0.0-beta.10

* [local filesystem service example] (security) Multipart part uploads are stored only inside their upload session. The part upload URL rejects invalid upload ids and part numbers (400), unknown or finished sessions (404) and read-only stores (412). The resource address in the URL no longer takes part in the stored path.
* [local filesystem service example] (security) Multipart completion no longer reads a file named by the client. Each part upload returns an opaque receipt in the `x-nvidia-storage-part-receipt` header, which clients hand back as the part's completion header, as listed in `completion_header_names`. Completion reads only the parts stored in that session. A multipart upload started on an earlier version must be restarted.
* [local filesystem service example] An advertised root with no content exists and enumerates as empty in the `no_empty` and `hybrid` folder modes too, and deleting an empty root no longer removes the store's content directory.
* [local filesystem service example, conformance tests] (breaking) Both packages require Python 3.11 or later, and their Docker images use `python:3.12-slim`. Their locks move to fixed releases of `filelock`, `certifi`, `virtualenv` and `black`.
* [build] The `opentelemetry-api` pin excludes only 1.46.0 instead of everything from 1.46.
* [REST] Every schema property and path parameter of the capabilities, fileobject, filefolder and versioning OpenAPI specifications (v1alpha, v1beta, v1beta2) now has a `description`, so API reference generators show it. Documentation only.
* [proto] Fixed the `VersionsOrder` value comments in versioning v1alpha, v1beta and v1beta2: `VERSIONS_ORDER_NEWEST_FIRST` lists the newest version first and `VERSIONS_ORDER_OLDEST_FIRST` the oldest first. Comments only.

# 1.0.0-beta.9

* [conformance tests] The native metadata scenario `Native metadata support query rejects version addresses` takes the version address from `EnumerateVersions` instead of appending `;1` to the object's address. `;N` is the version syntax of the local filesystem service example, not part of the API; on services backed by object stores, `<name>;1` is an ordinary object name. The scenario now requires versioning v1alpha. The API itself is unchanged.

# 1.0.0-beta.8

* [REST, gRPC] Promoted `ListRoutes` from the v1alpha CapabilitiesService to v1beta: `rpc ListRoutes` with `ListRoutesRequest`, `ListRoutesResponse` and `Route` in `nvidia.omniverse.storage.capabilities.v1beta`, and `GET /capabilities/routes` in `openapi/capabilities/v1beta`. The contract is the v1alpha one, unchanged: the `wildcard_pattern` grammar (`*` for one identifier segment, a trailing `**` for everything beneath) and the most-specific-route rule for addresses that several deployments advertise. Additive: the existing v1beta RPCs are unchanged, and a service that advertises capabilities v1beta now also answers `ListRoutes`.
* [REST, gRPC] Added `resource_address` (field 3) to the v1beta Versioning `VersionInfo`, and the matching optional property to its OpenAPI schema: on storage with versions, the address of that version, the one v1beta2 reports as its `versioned_resource_address`, to read it with fileobject `ReadFromAddress` (or v1beta2 `Read`). Its form is storage specific and opaque to clients, for example `<address>?version-id=<id>` on object stores with versions and `<address>?&<N>` for checkpoints of aliased (`omniverse://`) storage. It is empty (REST: absent or null) on storage without versions, where the plain resource address already names the only instance, and from services that predate it; read the version through its resource identity then. Additive: `VersionInfo.resource_info` and its resource identity are unchanged.

# 1.0.0-beta.7

* [REST, gRPC] Added the v1beta2 FileObject, FileFolder and Versioning APIs, which address data objects by `resource_address` and validate them by `etag` and have no `ResourceIdentity`. Compared with v1beta: `ResourceInfo` carries `resource_address` (always the plain, unversioned address), `etag` and `versioned_resource_address` (names the exact instance, readable through `Read`) instead of `resource_identity`; `Enumerate` returns `ResourceInfo` instead of `AddressInfo`; the identity-based `Read`, `previous_version` and `Redirect.method` are gone; with no identity left to tell apart, the address-based operations carry the plain names `Read`, `Copy` and `Move` (v1beta's `ReadFromAddress`, and the new copy and move by address), and the REST paths follow `/<api>/{address}/<sub-operation>` with the address as one percent-encoded path segment (for example `/fileobject/{resource_address}`, `.../copy`, `.../enumerate`, `.../upload-options`, `/filefolder/{folder_address}/list`, `.../liststat`, `.../folder-mode`); `Read`, `Write` and `Delete` take an `if_match_etag` conditional. The etag is always present and is a strong entity-tag in RFC 9110 syntax, quotes included, the same value in the JSON bodies and the gRPC messages. Over REST it is reported in the `x-nvidia-omniverse-storage-etag` response header and sent back in the `if_match_etag`, `if_match_source_etag` and `if_match_destination_etag` query parameters (like `fail_if_exists`), each holding exactly one etag compared byte-for-byte; v1beta2 does not use the standard `ETag` / `If-Match` headers, because an HTTP ETag validates a representation, which differs between a body and a redirect answer for the same instance. FileFolder v1beta2 is v1beta with `ListStat` entries reporting the v1beta2 `ResourceInfo`, plus `CreateFolder` and `GetFolderMode` promoted from v1alpha, so a folder that can be deleted can also be created. v1beta2 is a separate package, so v1alpha and v1beta clients are unaffected.
* [REST, gRPC] Deprecated the `ResourceIdentity` surface of the v1alpha and v1beta FileObject API in favour of v1beta2: `ResourceIdentity`, `resource_identity`, `Read`, `previous_version` and, in v1alpha, the identity-based `Copy` and `Move`. Only deprecation annotations were added; their wire format and behaviour are unchanged.
* [REST, gRPC] Deprecated the v1alpha Metadata API (`nvidia.omniverse.storage.metadata.v1alpha`, `openapi/metadata/v1alpha`) in favour of the standalone metadata API in metadata-protos. It will not be carried into v1beta2 or v1; it keeps working unchanged in v1alpha, and only deprecation annotations were added.

# 1.0.0-beta.6

* Added v1alpha native storage metadata to FileObject `Write`, `Read`, `Stat`, and FileFolder `ListStat`, including a capability query that clients can use before writing native metadata. The reference filesystem service persists this metadata per object version across direct, redirect, and multipart writes.
* Added v1alpha `IsVersioned` (VersioningService) and `IsReadOnly` (FileObjectService) capability queries for any resource address. The reference filesystem service now supports versioned, unversioned, and read-only modes, with dedicated conformance coverage.
* Expanded the v1alpha Metadata API with namespace-aware `GetMetadataBatch`, `DeleteMetadataBatch`, and `QueryMetadata` operations. The existing single-item REST endpoints remain available for default-namespace access but are now deprecated.
* **Breaking (v1alpha):** Redesigned `UpdateMetadataBatch` request and response entries to use `ResourceLocation`, support per-entry namespaces, and use the shared batch error model introduced for the new batch operations.
* Defined FileObject `Enumerate` in v1alpha and v1beta to recursively return every data object below the requested enumerable address, including descendants at any depth.
* Clarified v1alpha `ListRoutes` wildcard matching and deterministic route selection: `*` matches one segment, trailing `**` matches descendants, and the most specific route wins with a lexicographic tie-break.
* Expanded conformance coverage to require identities returned by `Write`, redirect completion, and `Copy` to remain bound to the original bytes on versioned storage. On unversioned storage, superseded identities must return `NOT_FOUND`/404 rather than resolve to replacement bytes.
* Fixed the reference filesystem service's optimistic writes so `previous_version` is checked atomically at commit time for direct, redirect, and multipart uploads.
* Tightened the reference Metadata API's `resource_identity` validation. Batch operations now return per-entry `INVALID_ARGUMENT` for invalid identities, while `QueryMetadata` returns request-level `INVALID_ARGUMENT`/HTTP 400.
* Fixed published OpenAPI specifications whose `$ref` keys were stripped by the OSS bundling step, producing invalid YAML.

# 1.0.0-beta.5

* Added `fail_if_exists` parameter to `WriteParameters`, `CopyRequest`, and `MoveRequest` of the FileObject API.
* Added `UpdateMetadataBatch` to the Metadata API.

# 1.0.0-beta.4

* Improved local filesystem example startup defaults so backend environment variables (including `FILESERVICE_STATIC_DIR`) are honored when no backend subcommand is provided.
* Updated local filesystem example Docker defaults and documentation to keep backend startup behavior consistent.
* Improved REST conformance tests for compatibility with newer FastAPI behavior, including metadata request handling and write/upload flow checks.
* Updated documentation and OSS release packaging to include both `v1beta` and `v1alpha` API specifications.

# 1.0.0-beta.2

* Added a reference implementation of the Storage API using Python and the local filesystem as an example.
* Added a conformance test suite documenting behavioral expectations of any Storage API implementation using Gherkin BDD,
and a runnable implementation in Python that can be used to test any storage service for specification adherence.
* Now including a v1alpha channel as a preview of functions that might make it into v1beta.
  * The FileObjectService support copy and move in the v1alpha version.
  * The FileFolderService supports CreateFolder and GetFolderMode in v1alpha, allowing for different handling of empty folders to be exposed by a service implementation.
  * The CapabilitiesService got an additional function, ListRoutes, that can be used  in setups with more than one storage service instance serving different resource addresses.
  * The VersioningService adds experimental support for versioned resource addresses in addition to resource identities.
  * Added a new MetadataService in v1alpha, which can be used to store arbitrary metadata on resource addresses or resource identities. 

# 1.0.0-beta.1

Initial closed availability release.
