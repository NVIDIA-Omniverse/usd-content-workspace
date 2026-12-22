<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Permissions API

Connect your policy engine to the [Permissions API](../../permissions/api/README.md) so clients can check an action against a resource. This guide targets the checked-out `v1beta` contract, not a combined stack release. The reference Permission Service is replaceable; clients depend on its supported request and decision semantics.

## Before You Begin

Use a development deployment with a dedicated test identity and resource. Install the Rust toolchain selected by the [workspace toolchain file](../../permissions/reference/permission-service/rust-toolchain.toml), a C/C++ build toolchain, and Protocol Buffers compiler as described in the [service build guide](../../permissions/reference/permission-service/README.md). Run the commands from the repository root; each subshell selects the component workspace so its toolchain applies.

For an authenticated target, obtain a short-lived API token through your identity tooling. Set `TOKEN_FILE` to a private JSON token file containing string `access_token` and RFC 3339 string `expires_on`. Keep its contents out of commands and reports. The configured `principal` must match the identity claim your service uses; asking about a different identity requires a separate authorization grant.

The conformance client's native dependencies also require `pkg-config` and OpenSSL development headers/libraries. On Debian or Ubuntu the package names are `pkg-config` and `libssl-dev`, alongside the C/C++ build toolchain. Install the equivalent development packages on other systems. Verify discovery before building:

```bash
# Run in a Bash terminal.
pkg-config --modversion openssl
```

Expect an OpenSSL version and exit status 0. `Package openssl was not found` or an `openssl-sys` build failure means these prerequisites are incomplete; install or configure the development packages and rerun the build. A runtime OpenSSL executable alone is insufficient.

## Implement the Decision Contract

Implement `CheckPermission` and `CheckPermissionBatch`. Use the [Protobuf definitions](../../permissions/reference/permission-service/protos/) and [OpenAPI schemas](../../permissions/reference/permission-service/openapi.json) for the complete field types and error responses. Do not convert a skipped batch result into an allow decision.

The exercise maps these inputs to your policy engine:

| Input | Type | Required | Meaning and Allowed Values |
| --- | --- | --- | --- |
| Principal ID | String | Yes for this exercise | Stable identity configured in your test policy. |
| Action service and name | Strings | Yes | `conformance-test` and `read` in the example; together identify the permission. |
| Resource type and ID | Strings | Yes | `ConformanceTestResource` and `conformance-test-resource` in the example. |
| Batch condition | Contract enum or REST string | No | `and`, `or`, or unspecified; determines summary and short-circuit behavior. |
| Decision | Contract enum or REST string | Response | `allow`, `deny`, or `skip`; skip applies only to unevaluated batch actions. |

Create the implementation in a separate project, preserving imported component snapshots. Give an agent this exercise:

**Prompt**

```text
Read the checked-out Permissions v1beta Protobuf and OpenAPI contracts.
Create my policy adapter in a new project outside the component snapshots.
Map the authenticated principal, action service/name, and resource type/id
without changing their identifiers. Implement single and batch checks.

Seed a dedicated principal that may read one test resource. Leave the action
conformance-test-nonexistent:deny-action ungranted. Add tests for allow, deny,
and/or short-circuiting, and unspecified-condition evaluation of all actions.
Check missing and invalid credentials independently from denied permissions.

Build the adapter with its declared toolchain. Run the public conformance
client against REST and gRPC. Report commands, endpoint versions, pass/fail
counts, and skipped checks. Do not claim that conformance certifies my policy
engine's complete security model. Keep tokens out of output.
```

The exercise succeeds when both transports return matching decisions and the batch summary/skip behavior matches the contract. An unexpected allow, missing decision, or authentication bypass fails it.

## Test the reference policy locally

Use [the image build](full/build.md#build-the-rest-of-the-workspace) to create `permission-service`. Keep `IMAGE_PREFIX` and `TAG` set. Complete the native build checks above. From the workspace root run the [isolated policy exercise](full/lab/permissions.sh).

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/lab/permissions.sh
```

The script starts the reference image on randomly assigned loopback ports with authentication disabled. It mounts [one read grant](full/lab/policies.yaml) and [its action and resource type](full/lab/metadata.yaml) as read-only files. It runs the public REST and gRPC test client and stops only the container it created.

Expect `All 17 tests passed` with this snapshot. A denied seeded read points to a mismatched principal, action or resource. An allowed unknown action indicates an overly broad policy. Use this test to establish a baseline before switching to your own implementation. File-backed tests leave JWT validation, database writes and administrator access unverified.

## Build and Run the Conformance Client

Before running, configure one allow policy for the example principal, action, and resource. Use an isolated policy store: a blanket permit would invalidate the suite's deny cases. Set `REST_URL`, `GRPC_URL`, `TEST_PRINCIPAL`, and `TOKEN_FILE` in your shell using this input contract:

| Variable | Type | Required | Value |
| --- | --- | --- | --- |
| `REST_URL` | URL string | Yes | Base URL of your Permissions REST service. |
| `GRPC_URL` | URL string | Yes | gRPC URL accepted by the client, such as `http://127.0.0.1:3010` for a loopback service. |
| `TEST_PRINCIPAL` | String | Yes | Identity allowed to perform the seeded read. |
| `AUTH_MODE` | String enum | No | Defaults to `authenticated`; use `loopback-no-auth` only for your intentionally unauthenticated private loopback implementation. |
| `TOKEN_FILE` | File path | For the authenticated command | Private token JSON described in [Before You Begin](#before-you-begin). |

These commands build the existing test client; they do not create an implementation or seed policies:

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  cd permissions/reference/permission-service
  cargo build --locked -p permission-service-conformance-test
)
```

A zero exit code builds the client. With your target running and fixtures ready, run both transports:

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  : "${REST_URL:?Set the Permissions REST base URL}"
  : "${GRPC_URL:?Set the Permissions gRPC URL}"
  : "${TEST_PRINCIPAL:?Set the seeded principal ID}"
  auth_args=()
  case "${AUTH_MODE:-authenticated}" in
    authenticated)
      : "${TOKEN_FILE:?Set the private token JSON path}"
      auth_args=(--enable-access-token-file --access-token-file-path "$TOKEN_FILE") ;;
    loopback-no-auth) ;;
    *) printf 'Invalid AUTH_MODE\n' >&2; exit 2 ;;
  esac
  cd permissions/reference/permission-service
  cargo run --locked -p permission-service-conformance-test -- \
    --rest-url "$REST_URL" --grpc-url "$GRPC_URL" \
    --principal "$TEST_PRINCIPAL" \
    --action-name read --action-service conformance-test \
    --resource-id conformance-test-resource --resource-type ConformanceTestResource \
    "${auth_args[@]}"
)
```

Expect all selected checks to pass and exit code zero. For a private loopback implementation intentionally built without authentication, set `AUTH_MODE=loopback-no-auth` before running the block. That branch requires no token file; retain the default `authenticated` mode on shared targets. The [suite reference](../../permissions/reference/permission-service/crates/permission-service-conformance-test/README.md) defines coverage and additional options.

## Recover and Integrate

| Failure | Recovery |
| --- | --- |
| `401 Unauthorized` or `UNAUTHENTICATED` | Refresh the token and check its issuer/audience against your validator. |
| `403 Forbidden` when probing another principal | Use the caller's identity or grant the required permission to inspect another principal. |
| The seeded read returns `deny`. | Check exact principal, service, action, resource type, and resource ID mappings. |
| The ungranted action returns `allow`. | Remove broad fixture grants and inspect the policy adapter; do not change the expected result. |
| `UNIMPLEMENTED` | Check the registered `v1beta` service descriptor and transport endpoint. |

After conformance, [advertise the implementation through Discovery](discovery.md) and connect a caller. Repeat an allowed read and denied write through [Storage enforcement](full/permissions.md#enable-storage-enforcement), confirming that denied writes leave stored bytes unchanged.
