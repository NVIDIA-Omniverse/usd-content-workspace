<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Test with curl

After a [Full Deployment](../deploy.md), use Bash, curl, jq and cmp to verify **Discovery** and read a known file from **Storage**. You can run this check without Kit or Navigator. If you deployed the MicroK8s filesystem adapter, use the [Local Developer Deployment curl test](../connect.md) instead.

**Prompt**

```text
Follow docs/getting_started/full/test-with-curl.md for the shared deployment.
Show me the approved endpoints and file address. Read the file without
writing to Storage. Report the byte comparison and stop on any failure.
Keep credentials and private curl configuration out of the report.
```

## Before you begin

Run this read-only check from a client that trusts your deployment’s TLS certificates. Complete [Ingress Access](ingress.md#prepare-private-client-credentials). Get a readable file address and a local copy of the same version from the operator. Set these shell variables before running the commands.

| Variable | Type | Required | Value |
| --- | --- | --- | --- |
| `DISCOVERY_URL` | HTTPS URL | Yes | Approved Discovery base URL without a catalog path. |
| `AUTH_CONFIG` | File path | Yes | Private curl file with only the Authorization header for this deployment. |
| `STORAGE_URL` | HTTPS URL | Yes | Approved Storage REST base URL for the file, without a version suffix. |
| `ADDRESS` | Resource URI | Yes | Full, unencoded address of the known file. |
| `EXPECTED` | File path | Yes | Local copy of the original file for comparison. |

## Verify Discovery and read the file

```bash
# Run in a Bash terminal.
(
  set -euo pipefail
  # Check the trusted destinations before sending the private header.
  [[ ${DISCOVERY_URL:?Set DISCOVERY_URL} == https://* ]]
  [[ ${STORAGE_URL:?Set STORAGE_URL} == https://* ]]
  test -r "${EXPECTED:?Set EXPECTED}"
  storage=${STORAGE_URL%/}
  response=$(mktemp)
  trap 'rm -f "$response"' EXIT
  get() {
    local status
    status=$(curl -q --config "${AUTH_CONFIG:?Set AUTH_CONFIG}" --proto '=https' \
      -fsS --max-time 60 -o "$response" -w '%{http_code}' "$1")
    [[ $status == 200 ]] || { echo "Unexpected HTTP $status" >&2; return 1; }
  }
  get "${DISCOVERY_URL%/}/api/v2/services"
  jq -se --arg url "$storage" 'length == 1 and (.[0] |
      ."schema-version" == 2 and any(.services[]?;
        (.rest.url? // "" | rtrimstr("/")) == $url and
        any(.rest.endpoints[]?; .name == "fileobject" and .versions.v1beta != null)))' "$response" >/dev/null
  echo "PASS Discovery: $storage"

  # Read only from the approved endpoint and compare every byte.
  encoded=$(jq -rn --arg uri "${ADDRESS:?Set ADDRESS}" '$uri|@uri')
  get "$storage/v1beta/fileobject/by-address/$encoded?download_preference=body"
  cmp "$response" "$EXPECTED"
  echo "PASS Storage: downloaded bytes match the original"
)
```

Expect both `PASS` lines and exit status zero. If the first line is missing, compare the approved URL with the [external catalog](discovery.md#check-both-catalogs). For `401 Unauthorized`, check the token audience and expiry. For `403 Forbidden`, verify read access to this file. If `cmp` reports a difference, verify the file version and backend.

This check establishes read access for one identity. Continue with the [writer, reader and denial tests](integration-tests.md#compare-two-identities) before sharing the deployment. Use the scene from those tests for [Testing in Kit](kit-testing.md).
