<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# User Info API

Expose your directory through the [User Info API](../../user-identity/api/README.md) so clients and policy tools use consistent user and group IDs. This guide targets the checked-out `v1beta` contract. Microsoft Graph is the reference provider; a compatible service can use another directory.

## Before You Begin

Prepare a development directory containing at least one user with an email address, one group, and one direct group member. The conformance client samples these fixtures from the running service; it cannot validate a completely empty directory.

Install the toolchain selected by the [User Info workspace](../../user-identity/reference/microsoft-graph-userinfo-service/rust-toolchain.toml) and its [build prerequisites](../../user-identity/reference/microsoft-graph-userinfo-service/README.md). Start commands at the repository root. For an authenticated target, set `TOKEN_FILE` to a private JSON file from your identity tooling with string `access_token` and RFC 3339 string `expires_on`; do not print its contents.

## Implement Identity and Membership

Use the [Protobuf definitions](../../user-identity/reference/microsoft-graph-userinfo-service/protos/) and [OpenAPI schemas](../../user-identity/reference/microsoft-graph-userinfo-service/openapi.yaml) for exact fields, pagination, filters, and error mapping. Preserve the same user/group IDs across lookups, memberships, and permissions.

These are the exercise's data requirements:

| Data | Type | Required | Meaning and Constraint |
| --- | --- | --- | --- |
| User and group IDs | Strings | Yes | Stable directory identifiers, preserved across REST and gRPC. |
| User email | String field | At least one fixture | Nonempty on a user within the sample window. |
| Group membership | User/group relationship | At least one fixture | Direct membership exposed in both user-to-group and group-to-user queries. |
| REST page `items` | Array of records | Response | Records matching the requested filter; full envelope in the OpenAPI schema. |
| `--page-limit` | Positive integer | No | Defaults to `20`; increases the fixture-sampling window for sparse directories. |

Use this agent exercise in a separate implementation project:

**Prompt**

```text
Read the User Info v1beta contracts and the public conformance client's
fixture requirements. Create my directory adapter outside the imported
component directories. Implement current-user lookup, user/group lookup,
filters, pagination, and direct membership in both directions.

Seed one email-bearing user and one group with a direct member. Define where
bearer-token validation happens before using the caller's identity. Add tests
for unknown IDs, empty pages, filter mismatches, and an invalid credential.

Build and run the implementation. Run the public REST and gRPC conformance
client against it. Show the sampled fixture IDs, pass/fail counts, and the
configured contract version without exposing tokens or directory secrets.
Verify current-user identity separately; do not treat that check as proof of
permission enforcement on other directory operations.
```

Success means both transports agree on identifiers, filtering, pagination, and direct memberships. Unknown identifiers must map to the documented not-found response, not a fabricated empty record.

## Build and Run the Conformance Client

Build the existing suite from the repository root:

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  cd user-identity/reference/microsoft-graph-userinfo-service
  cargo build --locked -p userinfo-conformance-test
)
```

Expect a successful build and zero exit code. Before running it, start your implementation and make the seeded directory readable by the test identity. Supply these inputs:

| Variable | Type | Required | Value |
| --- | --- | --- | --- |
| `REST_URL` | URL string | Yes | Service base URL; do not append `/api/v1beta`. |
| `GRPC_URL` | URL string | Yes | Target gRPC URL. |
| `AUTH_MODE` | String enum | No | Defaults to `authenticated`; use `loopback-no-auth` only for your intentionally unauthenticated private loopback implementation. |
| `TOKEN_FILE` | File path | For authenticated run | Private token JSON from [Before You Begin](#before-you-begin). |

Run both transport suites with the installed workspace toolchain:

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  : "${REST_URL:?Set the User Info REST base URL}"
  : "${GRPC_URL:?Set the User Info gRPC URL}"
  auth_args=()
  case "${AUTH_MODE:-authenticated}" in
    authenticated)
      : "${TOKEN_FILE:?Set the private token JSON path}"
      auth_args=(--access-token-file "$TOKEN_FILE") ;;
    loopback-no-auth) ;;
    *) printf 'Invalid AUTH_MODE\n' >&2; exit 2 ;;
  esac
  cd user-identity/reference/microsoft-graph-userinfo-service
  cargo run --locked -p userinfo-conformance-test -- \
    --rest-url "$REST_URL" --grpc-url "$GRPC_URL" \
    "${auth_args[@]}"
)
```

For a TLS gRPC endpoint, append `--grpc-tls-enabled`. Omit that flag for a private loopback plaintext endpoint. For an intentionally unauthenticated loopback implementation, set `AUTH_MODE=loopback-no-auth` before running the block; that branch requires no token file. Do not disable a shared deployment's authentication.

Expect `PASS` results and exit code zero with no skipped fixture requirement. The [suite reference](../../user-identity/reference/microsoft-graph-userinfo-service/crates/userinfo-conformance-test/README.md) lists the selected requests and output behavior. A successful build alone is not a passing conformance run.

## Recover and Integrate

| Exact Error or Failure | Recovery |
| --- | --- |
| `Fixture sampling` fails. | Add the required user, nonempty email, group, and direct member, or raise `--page-limit` to reach existing fixtures. |
| `UNAUTHENTICATED` or HTTP `401` | Refresh the credential and check the token-validation boundary. |
| `PERMISSION_DENIED` or HTTP `403` | Grant the test identity the required directory operations; do not classify authorization denial as a missing record. |
| `NOT_FOUND` for a seeded member | Compare the group/member IDs and verify direct membership through both transports. |
| `UNIMPLEMENTED` | Check that the endpoint serves the `nvidia.omniverse.userinfo.v1beta.UserInfoService` descriptor. |

[Register the service with Discovery](discovery.md), then verify a client can find it. Use the [directory deployment checks](full/userinfo.md#verify-identity-and-membership) for the reference implementation. The reference service's current-user endpoint is exempt from permission checks, so test authorized directory-list operations separately.
