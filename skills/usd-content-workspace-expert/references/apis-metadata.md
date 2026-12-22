# Metadata API

This checkout contains the deprecated storage-namespaced v1alpha API and the top-level Metadata v1beta and v1beta2 contracts. Use the [Metadata sources](../../../metadata/api/) for wire definitions and the [Storage Service configuration](../../../storage/reference/storage-service/docs/helm/storage-metadata.rst) for backend settings. The [import record](../../../SOURCE_VERSIONS.md) and [changelog](../../../metadata/api/CHANGELOG.md) both identify package 0.7.0. Both OpenAPI files declare document version 1.0.0-beta.4. Select the wire package explicitly. Record the checkout revision and inspect the actual definitions before generating clients.

Key/value metadata attached to a resource address, a folder address or a resource identity (deprecated in v1beta and absent from v1beta2). Values are JSON values (`google.protobuf.Value`) with an ETag per key; keys live in a namespace (default namespace when omitted). Metadata is separate from FileObject *native* metadata, which is stored per object version through `WriteParameters.native_metadata` ([apis-storage.md](apis-storage.md#v1alpha-additions)).

Confirm which wire versions the target serves (Discovery catalog or [capture a deployment](versions-capture-a-deployment.md)) before generating a client.

## Two contracts, one backend

The [Storage Service](../../../storage/reference/storage-service/storage-service/src/service/mod.rs) registers storage.metadata.v1alpha, metadata.v1beta and metadata.v1beta2. Compare the first two below. For v1beta2 use the [location and route changes](#top-level-v1beta-and-v1beta2).

The optional [KeyValueAllowListService](../../../metadata/api/proto/nvidia/omniverse/metadata/v1beta/key_value_allow_list.proto) is a separate v1beta contract. It gets, replaces and deletes allowed keys and per-key values ([REST definitions](../../../metadata/api/openapi/metadata/v1beta/allow-list-api.yaml)). Confirm a provider implements it before calling it. The Storage Service registration above does not include it.

| | Storage-namespaced | Top level |
|---|---|---|
| Package | `nvidia.omniverse.storage.metadata.v1alpha` | `nvidia.omniverse.metadata.v1beta` |
| Definitions | [`storage/api/proto/.../metadata/v1alpha/metadata.proto`](../../../storage/api/proto/nvidia/omniverse/storage/metadata/v1alpha/metadata.proto), [`storage/api/openapi/metadata/v1alpha/`](../../../storage/api/openapi/metadata/v1alpha/metadata-api.yaml) | [`metadata/api/proto/.../v1beta/metadata.proto`](../../../metadata/api/proto/nvidia/omniverse/metadata/v1beta/metadata.proto), [`metadata/api/openapi/metadata/v1beta/`](../../../metadata/api/openapi/metadata/v1beta/metadata-api.yaml) |
| RPCs | `GetMetadata`, `UpdateMetadata`, `DeleteMetadata` (single item), plus `GetMetadataBatch`, `QueryMetadata`, `UpdateMetadataBatch`, `DeleteMetadataBatch` | batch and query only: `GetMetadataBatch`, `QueryMetadata`, `UpdateMetadataBatch`, `DeleteMetadataBatch` |
| `ResourceLocation` oneof | `resource_address` (1), `resource_identity` (2), `folder_address` (3) | v1beta uses a string address (1), deprecated `ResourceIdentity` message (2) or `FolderAddress` message (3). |
| Served by | Storage Service (all RPCs), filesystem reference (REST + gRPC) | Storage Service only |

The Storage Service backs both with the same metadata backend (PostgreSQL, DynamoDB; Cosmos DB is documented as non-functional in this snapshot), configured under `config.metadata` and bound per storage endpoint with `metadataBackend`. See [`storage-metadata.rst`](../../../storage/reference/storage-service/docs/helm/storage-metadata.rst) and [components-storage-service.md](components-storage-service.md).

## Batch semantics (both versions)

From the proto comments:

- Each entry succeeds or fails independently; the call succeeds if the request is well formed. Per-entry failures carry `BatchErrorEntry { code, message }` with `CODE_INVALID_ARGUMENT`, `CODE_NOT_FOUND`, `CODE_PERMISSION_DENIED`, `CODE_FAILED_PRECONDITION` (ETag mismatch), `CODE_INTERNAL`, `CODE_RESOURCE_EXHAUSTED` and `CODE_UNAVAILABLE` (both safe to retry with backoff).
- Responses are streamed and **unordered**; match each result to its request with the zero-based `request_index`.
- Updates and deletes accept `expected_etag` for optimistic concurrency; a successful update returns the new `etag`.
- Do not send conflicting writes to the same (namespace, address, key) in one batch: the top-level contract rejects duplicate update or delete entries.
- `QueryMetadata` returns every key and value for one location within one namespace, in pages.
- REST batch bodies are `{"requests": [...]}`; the v1alpha OpenAPI caps `requests` at 256 entries and addresses at 4096 characters.

## REST

### Storage-namespaced v1alpha (paths under `/v1alpha`)

| Method | Path | Operation |
|---|---|---|
| `POST` | `/metadata` | UpdateMetadataBatch |
| `DELETE` | `/metadata` | DeleteMetadataBatch |
| `POST` | `/metadata/get` | GetMetadataBatch |
| `POST` | `/metadata/query` | QueryMetadata |
| `POST` | `/metadata/{uri}` | GetMetadata — **deprecated** |
| `PUT` / `DELETE` | `/metadata/{uri}/{key}` | UpdateMetadata / DeleteMetadata — **deprecated** |

The Storage Service routes the same paths ([`storage-service/src/api/metadata/rest.rs`](../../../storage/reference/storage-service/storage-service/src/api/metadata/rest.rs)). The deprecated single-item endpoints address only the default namespace.

### Top-level v1beta and v1beta2

The [v1beta OpenAPI](../../../metadata/api/openapi/metadata/v1beta/metadata-api.yaml) and [Storage REST router](../../../storage/reference/storage-service/storage-service/src/api/metadata_api/rest.rs) agree on these operations.

| Operation | Method | Path |
| --- | --- | --- |
| GetMetadataBatch | POST | `/v1beta/metadata` |
| UpdateMetadataBatch | PUT | `/v1beta/metadata` |
| DeleteMetadataBatch | DELETE | `/v1beta/metadata` |
| QueryMetadata | POST | `/v1beta/metadata/query` |

The [v1beta contract](../../../metadata/api/proto/nvidia/omniverse/metadata/v1beta/metadata.proto) and the [service copy](../../../storage/reference/storage-service/storage-service-protos/proto/nvidia/omniverse/metadata/v1beta/metadata.proto) use the same location field numbers and types. Run the [lab verification](../../../docs/getting_started/full/lab.md#verify-the-data) to update and retrieve a key by address through gRPC.

For the same four REST operations use the `/v1beta2` prefix with the v1beta2 request schema. For [v1beta2](../../../metadata/api/proto/nvidia/omniverse/metadata/v1beta2/metadata.proto), choose exactly one of `resource_address` (string, field 1), `content_at_resource_address` (address and required ETag, field 2) or `folder_address` (string, field 3). Generate the bindings for the package the endpoint advertises. Keep address-level metadata separate from content-level metadata. See the [v1beta2 OpenAPI](../../../metadata/api/openapi/metadata/v1beta2/metadata-api.yaml).

## Example: read two keys (v1alpha, REST)

```bash
# Filesystem reference on localhost:8011; a deployed service needs TLS and a bearer token.
curl -s -X POST http://localhost:8011/v1alpha/metadata/get \
  -H 'Content-Type: application/json' \
  -d '{"requests":[
        {"resource_location":{"resource_address":"file-storage://fileservice/test.txt"},"user_metadata_key":"owner"},
        {"resource_location":{"resource_address":"file-storage://fileservice/test.txt"},"user_metadata_key":"status","namespace":"pipeline"}]}'
```

Check the exact JSON shape against [`openapi/metadata/v1alpha/metadata-api.yaml`](../../../storage/api/openapi/metadata/v1alpha/metadata-api.yaml) for the version you target; the v1alpha `UpdateMetadataBatch` entry changed incompatibly in unreleased Storage API source after 1.0.0-beta.4.

## Authorization

The Storage Service checks metadata operations through the Permission Service when `config.permissions.enabled` is true; `config.permissions.includeAclInAllKeys` controls whether the `acl` key is returned when no keys are requested ([`storage-permissions.rst`](../../../storage/reference/storage-service/docs/helm/storage-permissions.rst)). Action names are listed there. See [apis-permissions.md](apis-permissions.md).

## Generating bindings

```bash
# Top-level v1beta (self-contained, imports only google/protobuf/struct.proto)
cd metadata/api
python -m grpc_tools.protoc -I proto --python_out=. --grpc_python_out=. proto/nvidia/omniverse/metadata/v1beta/metadata.proto
```

`protoc` alone has no `--grpc_python_out` plugin; use `python -m grpc_tools.protoc` (as in [apis-storage.md](apis-storage.md#minimal-client-calls)) or your language's gRPC plugin. The storage-namespaced v1alpha proto imports the v1alpha `fileobject` and `filefolder` protos, so compile it with `--proto_path=storage/api/proto` and those files.

## Validation

There is no Metadata API conformance suite in this snapshot ([`metadata/conformance/README.md`](../../../metadata/conformance/README.md)). The 0.1.0 and 0.2.0 changelog entries describe a BDD suite and an in-memory example service in the source project; neither was imported here. Storage-namespaced v1alpha metadata is covered by the Storage API suite (`features/metadata/v1alpha/metadata.feature`); see [test-conformance.md](test-conformance.md#storage-api-conformance-suite). The Storage Service smoke test exercises the deprecated single-item v1alpha REST and gRPC calls.

Related: [components-metadata-api.md](components-metadata-api.md), [apis-storage.md](apis-storage.md).
