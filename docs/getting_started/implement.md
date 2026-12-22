<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Storage API

This guide applies to the checked-out Storage API snapshot; select the API versions your clients use. Use the [Storage contract](../../storage/api/README.md) to connect applications to a new backend. Start with the [Python templates](../../storage/api/templates/) for a prototype or use [Storage Core](../../storage/reference/storage-core/README.md) to build a Rust backend with gRPC and REST interfaces.

## Before You Begin

In this guide, an *adapter* is your implementation of the Storage API for one backend.

- Complete the [local adapter requirements](developer/requirements.md) and [direct file round trip](developer/get-started.md).
- Install [uv](https://docs.astral.sh/uv/), the Python package and project manager, with access to Python 3.12. The conformance suite runs in a Python 3.12 virtual environment that uv creates.
- Create your adapter in a separate project outside the imported component directories (`storage/`, `discovery/` and the others listed in [Repo layout](../overview/components.md)), which hold snapshots of upstream projects.
- Give the adapter a disposable storage root and keep its endpoint private while developing.

## Map Files to Your Backend

Choose a base URI and map addresses under it to objects in your system. These terms come from the [Storage API README](../../storage/api/README.md):

| Term | Meaning |
| --- | --- |
| Resource address | A URL that points to a mutable storage location, for example `s3://my-bucket/path/to/file.usd`. The address always refers to the latest version. |
| Resource identity | An opaque, immutable identifier for one specific version. Deprecated in `v1beta2`, which addresses versions by resource address and ETag. |
| Encoded resource address | The resource address percent-encoded as one URL path segment, as REST paths require; `file-storage://fileservice/hello.txt` becomes `file-storage%3A%2F%2Ffileservice%2Fhello.txt`. |

The Storage API defines these services; the [Storage Protobuf and OpenAPI contracts](../../storage/api/README.md) define every request and response field:

| Service | Operations | Purpose |
| --- | --- | --- |
| `FileObjectService` | `Enumerate`, `Stat`, `Read` / `ReadFromAddress`, `Write`, `Delete` | File operations. |
| `FileFolderService` | `List`, `CreateFolder` / `DeleteFolder` | Directory operations. |
| `CapabilitiesService` | `ListServices`, `ListTopLevelAddresses` | Advertised API versions and root locations. |
| `VersioningService` | `EnumerateVersions` | Version history of a file. |

Compare your adapter with the [filesystem example](../../storage/api/filesystem_example/README.md). Start with writing, reading and listing a file, then check how your backend handles missing objects, version history and concurrent updates.

## Check Compatibility

Use the [local example](developer/get-started.md#write-and-read-a-file) as a first round trip, substituting your endpoint and encoded resource address. Then [run the suite](#run-the-suite-against-your-adapter) in a dedicated test location. [run_tests.sh](../../storage/api/run_tests.sh) is the Storage API test runner that starts a backend and runs the suite. From `storage/api/`, run `./run_tests.sh --help` to select the backend and tests. Use `--test-only` for an adapter that is already running.

To make your adapter discoverable, implement the [Discovery API](discovery.md).

## Run the Suite Against Your Adapter

Before you begin, use a disposable store with no other writers. The suite creates and removes test resources. The [local deployment](developer/deploy-the-stack.md) exposes the reference adapter on ports 18011 and 15051. Keep both listeners running.

### Install the Test Package

From the repository root, install the test package with uv. This repository snapshot includes the generated Python bindings. You can skip the upstream generation instructions for an unchanged contract.

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  cd storage/api
  uv venv --python 3.12 conformance_tests/.venv
  uv pip install --python conformance_tests/.venv/bin/python -e ./conformance_tests
)
```

Expect exit code zero and the file `storage/api/conformance_tests/.venv/bin/run-conformance-tests`. If `uv venv` fails because Python 3.12 is unavailable, make Python 3.12 available to uv and rerun the block. If `uv pip install` fails while downloading packages, check network access to the Python package index, then rerun the block.

### Select the Target

If you test the reference adapter, select these endpoints once in your shell. If you test your own adapter, set the variables in [Test Runner Variables](#test-runner-variables) to your target instead; do not run the reference assignments over them.

```bash
# Run in a Bash terminal.
export TEST_STORAGE_API_REST_ENDPOINT=http://127.0.0.1:18011
export TEST_STORAGE_API_GRPC_ENDPOINT=127.0.0.1:15051
export TEST_STORAGE_API_RESOURCE_BASE=file-storage://fileservice
```

### Start the Runner

After selecting the target, run this block from the repository root. It preserves your chosen endpoints and fails if any required value is missing:

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  : "${TEST_STORAGE_API_REST_ENDPOINT:?Set the target REST URL}"
  : "${TEST_STORAGE_API_GRPC_ENDPOINT:?Set the target gRPC host:port}"
  : "${TEST_STORAGE_API_RESOURCE_BASE:?Set the disposable writable test root}"
  cd storage/api
  conformance_tests/.venv/bin/run-conformance-tests -x --tb=short
)
```

Expect a pytest summary and exit code zero. Record the number passed, failed and skipped. The `-x` option stops at the first failed check. Repeat without `-x` to collect all failures. If you see `No such file or directory`, check that you installed the package in `storage/api/conformance_tests/.venv` and ran the script from `storage/api`.

### Test Runner Variables

For another backend, set these environment variables in the same shell before repeating only the block in [Start the Runner](#start-the-runner). Use the [test configuration reference](../../storage/api/conformance_tests/README.md#core-storage-api-configuration) to select additional features.

| Variable | Type | Required | Value and purpose |
| --- | --- | --- | --- |
| `TEST_STORAGE_API_RESOURCE_BASE` | URI string | Yes for the runner | Writable test root. The example uses `file-storage://fileservice`. |
| `TEST_STORAGE_API_REST_ENDPOINT` | URL string | Yes for the runner | HTTP or HTTPS base URL. The default is `http://localhost:8011`. |
| `TEST_STORAGE_API_GRPC_ENDPOINT` | String | Yes for the runner | Host and port. The default is `localhost:50051`. |

## Implement a Backend With an Agent

Before beginning, provide the chosen backend, disposable base URI, and supported API versions. The [Storage Protobuf and OpenAPI contracts](../../storage/api/README.md) are the authority for request fields, resource addresses, version identities, and errors. A filesystem directory and an object-store prefix require different adapters even when they serve the same contract.

**Prompt**

```text
Read the Storage API contracts and filesystem example in this checkout.
Create my adapter in a new project outside the imported component snapshots.
Map a dedicated test base URI to my backend. Implement write, read, list, stat,
and the version operations I intend to advertise. Use the contract's error
codes for unknown objects, invalid inputs, and denied operations.

Save two different versions of a small file. Read the latest by address and
read the earlier version through the supported version identifier. Assert byte
content, not merely HTTP success. Test missing objects, concurrent updates,
and restart persistence. Do not advertise unsupported versioning capabilities.

Build and start the adapter with documented prerequisites. Run the public
conformance suite using the endpoints and disposable root I supplied. Record
passed, failed, and skipped tests. Call the same file through a client that
learns the endpoint from Discovery. Keep credentials out of code and reports.
```

The exercise passes when bytes and supported versions match, failure cases return the documented errors, and the selected conformance cases pass. A successful build or an advertised capability does not establish those behaviors.

## Diagnose a Failed Check

| Exact Error or Failure | Recovery |
| --- | --- |
| `Connection refused` | Verify the adapter is running and both configured ports match the listener or port forwards. |
| `UNIMPLEMENTED` | Check the gRPC package/method and advertised API version. |
| `NOT_FOUND` for a file just written | Compare the base URI and address encoding used by the writer and reader. |
| `PERMISSION_DENIED` | Verify access to the disposable root; do not grant unrelated production paths. |
| A version test fails because the bytes read by address or by version identifier differ from the bytes written. | Inspect version mapping and concurrent-update handling; preserve the failing test before changing the adapter. |

Use the [deployment troubleshooting guide](full/troubleshooting.md) for transport and discovery failures. After correcting an adapter, rerun the failed case and the complete selected suite; retain skipped feature cases in the report.
