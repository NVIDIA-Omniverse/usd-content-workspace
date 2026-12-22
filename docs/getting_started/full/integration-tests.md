<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Integration Tests

Verify the deployed services with the same clients and permissions that users will have. Keep the [isolated source tests](lab.md) as a separate result. A successful chart render cannot establish connectivity, access control or data persistence.

## Before you begin

Complete [Ingress Access](ingress.md) and [Test with curl](test-with-curl.md). Use a disposable test prefix, known identities, a client outside the cluster and trusted HTTPS routes. Use Bash, curl, jq and cmp. Keep your auth files outside the repository, readable only by you. Each curl file must set just an Authorization header using your credential workflow. Do not add redirects, URLs or disabled TLS checks.

## Check the test client

Before using any credentials, check the [access script](check-access.sh) from the repository root.

```bash
# Run in a Bash terminal.
bash -n docs/getting_started/full/check-access.sh
```

Expect a zero exit code with no output. For `No such file or directory`, check the clone and current directory. This checks Bash syntax only. The next step makes authenticated requests and writes a disposable object.

## Compare two identities

Prepare these environment variables in the client shell. Use a third identity with no grant to test read denial.

| Variable | Type | Required | Value and purpose |
| --- | --- | --- | --- |
| `STORAGE_URL` | HTTPS URL | Yes | External REST base URL from the authenticated catalog, without a version suffix. |
| `PREFIX` | URI string | Yes | Writable disposable folder under the configured backend, ending in `/`. |
| `AUTH_CONFIG` | Private file path | Yes | Writer's curl configuration from [Ingress Access](ingress.md#prepare-private-client-credentials). |
| `READER_CONFIG` | Private file path | Yes | Read-only user's curl configuration. |
| `DENIED_CONFIG` | Private file path | Yes | Valid ungranted user's curl configuration. |

Check the [policy mapping](permissions.md#enable-storage-enforcement) first. Run the [access check](check-access.sh) from the workspace root. It creates a unique USD file and leaves it for the subsequent client tests.

```bash
# Run in a Bash terminal.
bash docs/getting_started/full/check-access.sh
```

Expect `PASS Storage access` and the canonical address. The writer and reader must receive the original bytes. The reader's replacement and the ungranted read must return `403`. The writer's final copy must match the original. A `401` means authentication failed and cannot establish the intended policy denial. An unexpected `2xx` for a denied request blocks sharing. Stop and inspect the principal, action and canonical path.

## Test each enabled workflow

| Check | Evidence to retain | First recovery step |
| --- | --- | --- |
| [Discovery](ingress.md#check-sign-in-bootstrap-and-enforcement) | Anonymous catalog denied, authorized catalog returns schema 2 and reachable URLs. | Check gateway binding and external service annotations. |
| [User Info](userinfo.md#verify-identity-and-membership) | Known directory user and group membership match. | Check Graph consent and cache freshness. |
| [Notifications](notifications.md#verify-delivery) | A subscribed writer sees the new object's address. | Check source queue, publish grants and folder listing. |
| [Navigator](navigator.md#deploy-navigator) and [Kit](kit-testing.md) | Browser download matches. An authorized stage edit survives reopening. | Compare auth settings, redirect origin and referenced assets. |
| [USD Search (experimental)](usd-search.md#verify-a-known-asset) | The folder listing and search hit contain the expected address. If configured, verify [change events](usd-search.md#step-5-index-changes-through-notifications-optional), [ingress denial](usd-search.md#step-6-protect-the-gateway-with-ingress-optional) and [catalog visibility](usd-search.md#step-7-register-search-with-discovery-optional). | Check the crawler identity, bucket, indexing progress and gateway capabilities. |
| [Thumbnails](thumbnails.md#enable-automatic-previews) | A new PNG returns a readable preview. | Check worker binding and metadata grants. |
| [Live Edit](live-edit.md#verify-a-real-session) | Second client sees the edit. An ungranted user cannot join. | Check the protected Storage HEAD route and Valkey. |

Run the [matching component suites](../../../skills/usd-content-workspace-expert/references/test-conformance.md) on disposable resources. Record unsupported features, skipped tests and missing prerequisites separately. Use [Troubleshooting](troubleshooting.md) to isolate the first failing dependency.

## Ask an agent to audit the run

**Prompt**

```text
Read docs/getting_started/full/integration-tests.md. Use only the approved
test context, prefix and private credential file paths I supply. Never print
credentials or signed URLs. Run the applicable tests and compare the writer,
reader and ungranted results. Report each workflow as passed, failed, blocked
or not selected. Give the command, redacted observation and first unmet
prerequisite for every failure. Do not change policies to make tests pass.
```
