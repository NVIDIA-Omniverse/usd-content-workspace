<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Thumbnails API

Connect a preview generator or existing previews to the [Thumbnails API](../../thumbnails/api/README.md). This guide targets the checked-out `v1alpha` contract. The reference Thumbnail Service and conversion worker are replaceable implementations.

## Before You Begin

Use a disposable source object that already exists in your development storage. The test identity needs access to the source and the association metadata. Some conformance cases request real generation and can leave previews behind; use a test prefix with an agreed cleanup policy. Disassociating a preview does not delete its image bytes.

Install the Rust toolchain selected by the [Thumbnail workspace](../../thumbnails/reference/thumbnail-service/rust-toolchain.toml) and its [build prerequisites](../../thumbnails/reference/thumbnail-service/README.md). Start the commands from the repository root. For authenticated tests, obtain a private token JSON file through your identity tooling; its required `access_token` field is a string. Never include the token itself in the command line.

The conformance client's native dependencies also require `pkg-config` and OpenSSL development headers/libraries. On Debian or Ubuntu the package names are `pkg-config` and `libssl-dev`, alongside the C/C++ build toolchain. Install the equivalent development packages on other systems. Verify discovery before building:

```bash
# Run in a Bash terminal.
pkg-config --modversion openssl
```

Expect an OpenSSL version and exit status 0. `Package openssl was not found` or an `openssl-sys` build failure means these prerequisites are incomplete; install or configure the development packages and rerun the build. A runtime OpenSSL executable alone is insufficient.

## Implement Associations and Generation Requests

Use the [OpenAPI schemas](../../thumbnails/reference/thumbnail-service/thumbnail.openapi.yaml) and [Protobuf definitions](../../thumbnails/reference/thumbnail-service/proto/) for complete request and response types. Implement `AssociateThumbnail`, `GetThumbnails`, and `DisassociateThumbnail` before integrating asynchronous `CreateThumbnails` work.

The exercise distinguishes these data and outcomes:

| Item | Type | Required | Meaning and Constraint |
| --- | --- | --- | --- |
| Source resource address | URI string | Yes | An existing test object, identical across associate/query/disassociate calls. |
| Thumbnail specification | Contract object | For association and generation | Use the exact image specification schema, including its format and dimensions. |
| Preview address | URI string | For an existing preview | Destination clients can read; do not substitute the source address. |
| Generation `failed` | Array in response | Response | Dispatch failures; an empty array does not prove the image was generated. |
| Advertised `specifications.maxItems` | Integer in OpenAPI | For this suite | `1000`; preflight checks the contract before the bound probe. |

Give an agent this exercise in a separate implementation project:

**Prompt**

```text
Read the Thumbnails v1alpha OpenAPI and Protobuf contracts. Create my adapter
outside the imported component directories. Associate an existing preview
with a disposable source asset, retrieve it, disassociate it, and retrieve
again. Assert that the second result no longer contains that association.

Implement the exact validation and error mappings for thumbnail specifications.
Register CreateThumbnails separately from the worker that generates output.
Run the public conformance client on both transports using a disposable
source object. Record generated-artifact cleanup as a separate responsibility.

For an end-to-end generation check, submit one supported source asset, wait
for a bounded interval, and verify both readable preview bytes and its returned
association. Report request acceptance separately from completed conversion.
```

The association exercise passes only when the returned record matches the requested source/specification and disappears after disassociation. Generation passes only when the worker produces a readable result and the API returns its association.

## Build and Run the Conformance Client

Build the existing client with the component's toolchain:

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  cd thumbnails/reference/thumbnail-service
  cargo build --locked -p thumbnail-conformance-test
)
```

A zero exit code establishes that the client built. Before executing it, start your target service, verify that the source object exists, and supply these inputs:

| Variable | Type | Required | Value |
| --- | --- | --- | --- |
| `REST_URL` | URL string | Yes, even for gRPC-only tests | Base URL serving the API and `/api-docs/openapi.json`. |
| `GRPC_URL` | URL string | For all/gRPC suites | Target gRPC endpoint. |
| `SOURCE_FILE` | URI string | Yes | Existing disposable source object. The suite may leave generated previews. |
| `AUTH_MODE` | String enum | No | Defaults to `authenticated`; use `loopback-no-auth` only for your intentionally unauthenticated private loopback implementation. |
| `TOKEN_FILE` | File path | For authenticated run | Private JSON file with string `access_token`. |

Run both transport suites against that fixture:

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  : "${REST_URL:?Set the Thumbnail REST base URL}"
  : "${GRPC_URL:?Set the Thumbnail gRPC URL}"
  : "${SOURCE_FILE:?Set an existing disposable source URI}"
  auth_args=()
  case "${AUTH_MODE:-authenticated}" in
    authenticated)
      : "${TOKEN_FILE:?Set the private token JSON path}"
      auth_args=(--access-token-file "$TOKEN_FILE") ;;
    loopback-no-auth) ;;
    *) printf 'Invalid AUTH_MODE\n' >&2; exit 2 ;;
  esac
  cd thumbnails/reference/thumbnail-service
  cargo run --locked -p thumbnail-conformance-test -- \
    --rest-url "$REST_URL" --grpc-url "$GRPC_URL" \
    --source-file "$SOURCE_FILE" "${auth_args[@]}"
)
```

Append `--grpc-tls-enabled` for TLS gRPC; omit it for a private loopback plaintext endpoint. For an intentionally unauthenticated loopback implementation, set `AUTH_MODE=loopback-no-auth` before running the block; that branch requires no token file. Do not disable authentication on a shared deployment.

Expect `[PASS]` for every selected case and exit code zero. A failed or skipped case makes the run nonzero. The [suite's coverage and cleanup limits](../../thumbnails/reference/thumbnail-service/crates/thumbnail-conformance-test/README.md) explain the generation probes, including the excess-work risk if an implementation accepts an over-limit request. Conformance does not wait for conversion completion.

## Recover and Integrate

| Exact Error or Failure | Recovery |
| --- | --- |
| `NOT_FOUND` or API-shaped HTTP `404` for `SOURCE_FILE` | Upload a test object or correct its canonical address. |
| `UNIMPLEMENTED` or a non-API HTTP `404` | Correct the service endpoint; distinguish a wrong route from a missing source. |
| `UNAUTHENTICATED` or HTTP `401` | Refresh the token and check its intended audience. |
| `PERMISSION_DENIED` or HTTP `403` | Check source, metadata, and queue permissions for the test identity. |
| OpenAPI preflight fails. | Make `/api-docs/openapi.json` reachable and align its schema with the implementation; do not skip the check. |
| The request is accepted but no preview appears. | Check worker delivery, conversion logs, output access, and metadata permissions using [Thumbnail deployment](full/thumbnails.md). |

After the checks, [register the service through Discovery](discovery.md) and inspect its preview in a client. Retain the generated files until their owner applies the test prefix's cleanup policy.
