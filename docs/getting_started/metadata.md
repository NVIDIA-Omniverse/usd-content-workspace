<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Metadata API

Associate key/value metadata with a resource using the [Metadata API](../../metadata/api/README.md). This exercise targets the checked-out `nvidia.omniverse.metadata.v1beta.MetadataService` contract. The reference Storage Service serves it when its metadata database is configured; you can implement the same contract over your own store.

## Before You Begin

Use two disposable resources and a dedicated metadata namespace. Choose the contract your client needs: this snapshot also contains `v1beta2`, which changes how resource locations are represented. Do not mix generated clients or request shapes between versions.

For the reference round trip, complete the [local Kubernetes lab](full/lab.md). It provides Storage and Metadata in a kind cluster. For a custom implementation, supply its running REST/gRPC endpoints and an authorized test identity before exercising writes. Keep the implementation in your own project outside the imported component directories.

## Implement the Batch Contract

The [v1beta Protobuf](../../metadata/api/proto/nvidia/omniverse/metadata/v1beta/metadata.proto) and [OpenAPI schema](../../metadata/api/openapi/metadata/v1beta/metadata-api.yaml) define the complete messages. Implement `GetMetadataBatch`, `UpdateMetadataBatch`, `DeleteMetadataBatch`, and `QueryMetadata`. Each batch entry can succeed or fail independently; responses can arrive out of order.

This exercise uses the following v1beta fields:

| Field | Type | Required | Meaning and Allowed Values |
| --- | --- | --- | --- |
| `requests` | Array of request entries | Batch request | Entries to process; follow the operation's schema. |
| `resource_location.resource_address` | String URI | This exercise | Address of one of the disposable resources; other location forms have separate schema branches. |
| `user_metadata_key` | String | Entry | Key such as `review`. |
| `user_metadata` | Protobuf `Value` / JSON value | Update entry | New metadata value, such as string `ready`. |
| `namespace` | Optional string | No | Overrides the server's default namespace for this entry. |
| `expected_etag` | Optional string | No | Conditional update/delete; must match the current metadata key's ETag if supplied. |
| `results` | Array of result entries | Batch response | Per-entry results, potentially across multiple streamed messages. |
| `results[].request_index` | Unsigned integer | Correlation | Zero-based position of the corresponding request entry. |
| `results[].success` or `results[].error` | Oneof outcome | Result entry | Exactly the operation-specific success or error outcome defined by the schema. |
| `error.code`, `error.message` | Enum, string | Error outcome | Machine-readable cause and diagnostic text. Do not infer success from the transport status alone. |

## Exercise a Custom Store With an Agent

Before starting, provide the two resource addresses, namespace, contract version, and test credentials through your existing private workflow. The agent should add tests to the new implementation project, not change the component snapshots.

**Prompt**

```text
Read the Metadata v1beta Protobuf and OpenAPI schemas in this checkout.
Implement a metadata service in a new project outside the component snapshots.
Keep the namespace and resource location in every metadata key's identity.

Write review=ready for resource A and review=draft for resource B in one batch.
Read both values and correlate results by request_index, not response order.
Return the result entries in reversed order in a test server to verify clients
still match them correctly. Update A using its returned ETag; then retry with
the old ETag and assert a failed-precondition result without changing A.

Delete B's key and verify that A remains. Test an unknown resource/key, a denied
identity, and one failed entry next to a successful entry. Restart with the
same durable store and verify retained values. Generate bindings with the
project's selected Protobuf toolchain and build/run its tests. Report the
exact commands, contract version, results, and anything not exercised.
```

Success requires independent batch results, correct `request_index` correlation, preserved namespace/resource isolation, and no write on an ETag mismatch. A successful HTTP or gRPC call containing an error entry is not a successful update.

## Run the Reference Round Trip

Deploy Storage and Auto Discovery in the [lab](full/lab.md). From the workspace root in the lab shell, run the verification script. It opens its own loopback port forwards and closes them on exit.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/verify.sh
```

Expect `PASS Metadata v1beta: review=ready` from the Metadata round trip, plus the lab's Storage checks, and exit code zero. If verification fails, use the lab's setup and recovery instructions before testing a custom store. This script checks a concrete shared-service workflow; it is not a complete Metadata conformance suite.

For your implementation, port the same public requests to your endpoints and add the batch, ETag, isolation, and restart cases from the exercise. Record each outcome. This snapshot has no standalone conformance suite for top-level Metadata `v1beta` or `v1beta2`. Storage's separate `storage.metadata.v1alpha` tests do not certify either top-level API.

## Recover and Integrate

| Contract Error or Failure | Recovery |
| --- | --- |
| `CODE_FAILED_PRECONDITION` | Read the current value and ETag, then resolve the concurrent update before retrying. |
| `CODE_NOT_FOUND` | Check the resource address, key, and namespace. Do not create a replacement resource silently. |
| `CODE_PERMISSION_DENIED` | Check the test identity's access to the resource and namespace. |
| `CODE_INVALID_ARGUMENT` | Compare the selected version's resource-location and value schemas with the request. |
| `CODE_UNAVAILABLE` or `CODE_RESOURCE_EXHAUSTED` | Retry only affected entries with backoff, preserving already successful results. |
| `UNIMPLEMENTED` | Confirm the endpoint registers the intended Metadata package and method. |

After the tests, [advertise Metadata through Discovery](discovery.md) and verify the consuming client can query the same resource. The [reference metadata configuration](../../storage/reference/storage-service/docs/helm/storage-metadata.rst) describes the Storage Service's database setup; it does not constrain your custom store's internal design.
