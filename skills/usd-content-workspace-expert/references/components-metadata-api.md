# Metadata API — component map

The [Metadata API reference](apis-metadata.md) compares v1alpha, v1beta and v1beta2. The workspace contains the top-level API specifications and the Storage Service implementation. Use the [developer guide](../../../docs/getting_started/metadata.md) to test a compatible implementation.

## Files

| Question | Go to |
|---|---|
| gRPC contract (package `nvidia.omniverse.metadata.v1beta`; RPCs `GetMetadataBatch`, `QueryMetadata`, `UpdateMetadataBatch`, `DeleteMetadataBatch`, all server-streaming) | [`proto/nvidia/omniverse/metadata/v1beta/metadata.proto`](../../../metadata/api/proto/nvidia/omniverse/metadata/v1beta/metadata.proto) |
| [v1beta2 gRPC contract](../../../metadata/api/proto/nvidia/omniverse/metadata/v1beta2/metadata.proto) | [v1beta2 OpenAPI](../../../metadata/api/openapi/metadata/v1beta2/metadata-api.yaml) |
| REST contract | [`openapi/metadata/v1beta/metadata-api.yaml`](../../../metadata/api/openapi/metadata/v1beta/metadata-api.yaml) |
| History and intentional differences from the storage-namespaced API | [`CHANGELOG.md`](../../../metadata/api/CHANGELOG.md) |
| Generating bindings | [`README.md`](../../../metadata/api/README.md#generating-bindings) |
| Conformance | [`metadata/conformance/README.md`](../../../metadata/conformance/README.md): none |
| Implementation configuration (backends PostgreSQL/DynamoDB/Cosmos DB, binding per storage endpoint) | [`storage/reference/storage-service/docs/helm/storage-metadata.rst`](../../../storage/reference/storage-service/docs/helm/storage-metadata.rst), [components-storage-service.md](components-storage-service.md) |
| The older storage-namespaced API (`nvidia.omniverse.storage.metadata.v1alpha`) | [components-storage-api.md](components-storage-api.md), [apis-metadata.md](apis-metadata.md#two-contracts-one-backend) |
| Security reporting, license | [`SECURITY.md`](../../../metadata/api/SECURITY.md), [`LICENSE.txt`](../../../metadata/api/LICENSE.txt) (Apache-2.0) |

## Verify the version

The [changelog](../../../metadata/api/CHANGELOG.md) and [source inventory](../../../SOURCE_VERSIONS.md) both identify package 0.7.0. Its OpenAPI document version is 1.0.0-beta.4. Use the files at the recorded Git revision and confirm the API package in Discovery. The checked-in v1beta and v1beta2 contracts differ in how they identify content. Use [the field mapping](apis-metadata.md#top-level-v1beta-and-v1beta2) before generating bindings.

The [isolated lab](../../../docs/getting_started/full/lab.md) tests v1beta by resource address. It does not test every operation or v1beta2. Use [the customization exercises](../../../docs/getting_started/metadata.md) for batch, identity and error handling.
