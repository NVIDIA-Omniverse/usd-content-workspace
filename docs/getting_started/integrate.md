<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Connect your application

This guide takes an application from no connection to an authenticated round trip with a running Omniverse Storage APIs deployment. Your application signs in, finds the Storage service through Discovery, writes and reads a file over REST and gRPC, and receives a change event from Notifications. Each step uses Bash, curl, jq and grpcurl, so you can repeat it from any client host and then port the same requests to your own code.

The steps use these terms:

| Term | Meaning |
| --- | --- |
| Deployment | An Omniverse Storage APIs stack that someone has installed, for example with the [Full Deployment](deploy.md) guide. |
| Discovery URL | The HTTPS base URL of the Discovery service. Clients start here. It serves the sign-in configuration and the service catalog. |
| Service catalog | The JSON list of services and API versions at `/api/v2/services`, described in the [Discovery API](../../discovery/api/README.md). |
| Resource address | The URI that names a file or folder in Storage, for example `s3://bucket/scenes/cube.usda`. |
| Access token | A short-lived OpenID Connect (OIDC) bearer token that your identity provider issues. Every service checks it. |
| Service principal | The identity your application signs in as when no user is present, for example an Entra ID app registration. |

This guide uses the client credentials grant, which suits a service or a test client. An interactive application signs users in with the authorization code flow of its identity provider's library instead. Steps 2 to 6 stay the same.

**Prompt**

```text
Follow docs/getting_started/integrate.md against the deployment I name.
Show me the Discovery URL, the test folder and which steps write data.
Stop at the first failing check and report its exact error text.
Never print the client secret or the access token.
```

## Before you begin

Get these from the operator of the deployment:

- The Discovery URL, served over HTTPS with a certificate your client trusts.
- A service principal (client ID and client secret) and the API scope for client-credential tokens. For Entra ID, the scope has the form `api://` followed by the API's application ID and `/.default`.
- Read and write permission for that principal on one disposable test folder. Operators grant it with [Permission Service policies](full/permissions.md).
- The external URL of the Event Consumer Service, if the deployment runs [Notifications](full/notifications.md).

Install Bash, curl 7.76 or later, jq 1.6 or later, cmp and [grpcurl](https://github.com/fullstorydev/grpcurl). Open a terminal at the root of a clone of this repository, because step 5 reads the Storage API protocol buffer files from it.

Set these variables in that terminal. Store the client secret in a file that only you can read.

| Variable | Type | Required | Value |
| --- | --- | --- | --- |
| `DISCOVERY_URL` | HTTPS URL | Yes | Discovery base URL, without a path. |
| `CLIENT_ID` | String | Yes | Client ID of the service principal. |
| `CLIENT_SECRET_FILE` | File path | Yes | File that contains only the client secret. |
| `API_SCOPE` | String | Yes | Scope for client-credential tokens. |
| `TEST_FOLDER` | Resource address | Yes | Disposable folder ending in `/`, where the principal can write. |
| `EVENTS_URL` | HTTPS URL | For step 6 | Event Consumer Service base URL, without a path. |

## Step 1: Read the sign-in configuration

Discovery publishes how to sign in at `/api/v2/auth-config`. This route needs no token.

```bash
# Run in a Bash terminal.
curl -q -fsS "${DISCOVERY_URL:?Set DISCOVERY_URL}/api/v2/auth-config" | tee auth-config.json | jq .
```

Expect a JSON object like this one, with your deployment's values:

```json
{
  "_comment": "OpenID Authentication",
  "openid_configuration": "https://login.microsoftonline.com/example-tenant/v2.0/.well-known/openid-configuration",
  "clients": {
    "default": { "client_id": "11111111-2222-3333-4444-555555555555", "scope": "openid offline_access" }
  }
}
```

| Field | Type | Always present | Description |
| --- | --- | --- | --- |
| `openid_configuration` | URL string | Yes | OpenID provider metadata URL. Step 2 reads the token endpoint from it. |
| `clients` | Object | Yes | Client registrations by name. `default` is always present; `client_library` and `navigator` fall back to it. |
| `clients.<name>.client_id` | String | Yes | Client ID that interactive applications use to sign users in. |
| `clients.<name>.scope` | String | Yes | Space-separated scopes for user sign-in. |
| `_comment` | String | No | Free text set by the operator. |

If curl prints `curl: (22) The requested URL returned error: 401`, the gateway is protecting the auth-config route; give the operator the [ingress recovery steps](full/ingress.md#recover-from-a-failure). If it prints `curl: (60) SSL certificate problem`, install the deployment's certificate authority on this host.

## Step 2: Get an access token

Read the token endpoint from the provider metadata, then request a token with the client credentials grant.

```bash
# Run in the same Bash terminal.
token_endpoint=$(curl -q -fsS "$(jq -r .openid_configuration auth-config.json)" | jq -er .token_endpoint)
TOKEN=$(curl -q -fsS "$token_endpoint" \
  --data-urlencode grant_type=client_credentials \
  --data-urlencode "client_id=${CLIENT_ID:?Set CLIENT_ID}" \
  --data-urlencode "client_secret@${CLIENT_SECRET_FILE:?Set CLIENT_SECRET_FILE}" \
  --data-urlencode "scope=${API_SCOPE:?Set API_SCOPE}" | jq -er .access_token)
printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" > auth.curl
chmod 600 auth.curl
echo "Token received: ${#TOKEN} characters"
```

Expect `Token received:` followed by a length of several hundred characters. The file `auth.curl` now holds the authorization header, so later commands do not show the token on their command lines. Delete `auth.curl` and `auth-config.json` when you finish.

If curl prints `curl: (22) The requested URL returned error: 400` or `401`, run the token request again without `-f` to read the provider's error. `invalid_client` means a wrong client ID or secret. `invalid_scope` means the scope does not name the deployment's API.

## Step 3: Find the Storage service in the catalog

The service catalog lists each service with its REST and gRPC URLs and the API versions it serves. Select Storage by its `fileobject` endpoint, not by host name.

```bash
# Run in the same Bash terminal.
curl -q --config auth.curl -fsS "$DISCOVERY_URL/api/v2/services" > catalog.json
STORAGE_REST=$(jq -er 'first(.services[] | select(any(.rest.endpoints[]?;
  .name == "fileobject" and .versions.v1beta != null)) | .rest.url) | rtrimstr("/")' catalog.json)
STORAGE_GRPC=$(jq -er 'first(.services[] | select(any(.grpc.endpoints[]?;
  .service == "nvidia.omniverse.storage.fileobject.v1beta.FileObjectService")) | .grpc.url)' catalog.json)
echo "Storage REST: $STORAGE_REST"
echo "Storage gRPC: $STORAGE_GRPC"
```

Expect two HTTPS URLs. Auto Discovery 1.2 and later serve the same catalog at `/api/v2beta/services`, their canonical path, and keep `/api/v2/services` as an alias. This guide uses `/api/v2/services` because every Auto Discovery release serves it.

The catalog fields this step uses:

| Field | Type | Description |
| --- | --- | --- |
| `schema-version` | Integer | `2` for this catalog format. |
| `services[].rest.url` | URL string | Base URL of the service's REST API. |
| `services[].rest.endpoints[].name` | String | REST API name, for example `fileobject`. |
| `services[].rest.endpoints[].versions` | Object | API versions served, keyed by version, for example `v1beta`. |
| `services[].grpc.url` | URL string | Base URL of the service's gRPC API. |
| `services[].grpc.endpoints[].service` | String | Fully qualified gRPC service name. |

If jq exits with status 4 and prints nothing, the catalog has no Storage service that serves `v1beta`; print `catalog.json` and compare it with the [Discovery deployment](full/discovery.md). If curl returns `401`, the token has expired or has the wrong audience; repeat step 2.

## Step 4: Write and read a file over REST

Write a small USD file into the test folder, then read it back and compare the bytes. A resource address is percent-encoded as one path segment.

```bash
# Run in the same Bash terminal.
printf '#usda 1.0\n\ndef Cube "Demo" {}\n' > cube.usda
ADDRESS="${TEST_FOLDER:?Set TEST_FOLDER}integrate-$(date +%s).usda"
encoded=$(jq -rn --arg uri "$ADDRESS" '$uri|@uri')
curl -q --config auth.curl -fsS -X PUT \
  "$STORAGE_REST/v1beta/fileobject/by-address/$encoded?data_object_size=30&upload_preference=body&fail_if_exists=true" \
  -H 'Content-Type: application/octet-stream' --data-binary @cube.usda -o /dev/null
curl -q --config auth.curl -fsS "$STORAGE_REST/v1beta/fileobject/by-address/$encoded?download_preference=body" | cmp - cube.usda
echo "PASS REST: 30 bytes match at $ADDRESS"
```

Expect `PASS REST` and the new address. If the write returns `403`, the principal lacks write permission on `TEST_FOLDER`. If it returns `409`, an object already exists at the address; run the step again to get a new name. The [Storage API reference](../../storage/api/README.md) lists every parameter.

This guide uses Storage API `v1beta`, which every Storage Service 1.2 release serves and which the other guides use. For new code, prefer `v1beta2`, which replaces resource identities with an address and an etag; the [0.x to 1.0 upgrade guide](../overview/migration-1.0.md#storage-api-plan-the-move-to-v1beta2) maps each call.

## Step 5: Read the same file over gRPC

Call `Stat` on the file through the gRPC API. grpcurl loads the service definition from the repository's protocol buffer files and sends the token as metadata.

```bash
# Run in the same Bash terminal, at the repository root.
grpcurl -import-path storage/api/proto \
  -proto nvidia/omniverse/storage/fileobject/v1beta/fileobject_service.proto \
  -rpc-header "authorization: Bearer $TOKEN" \
  -d "$(jq -cn --arg a "$ADDRESS" '{resource_address: $a}')" \
  "$(sed -E 's#^https?://##; s#/$##' <<< "$STORAGE_GRPC"):443" \
  nvidia.omniverse.storage.fileobject.v1beta.FileObjectService/Stat
```

Expect a JSON response whose `resourceInfo` reports a data object size of `30`. If grpcurl prints `Code: Unauthenticated`, repeat step 2. If it prints `Code: Unavailable`, check that the host serves gRPC on port 443 and that its certificate is trusted.

## Step 6: Receive a change event

The Event Consumer Service streams Storage events as server-sent events. Subscribe to the test folder in a second terminal, then write a file in the first terminal.

1. In a second Bash terminal at the same directory, set `EVENTS_URL` and `TEST_FOLDER`, then start the subscription:

   ```bash
   # Run in a second Bash terminal.
   filters=$(jq -cn --arg root "${TEST_FOLDER:?Set TEST_FOLDER}" \
     '[{event_type:"omni.storage.created",filters:[{filter_type:"starts_with_greedy",resource_id:$root}]}]')
   curl -q --config auth.curl -fsSN -G "${EVENTS_URL:?Set EVENTS_URL}/api/v1beta/events/stream" \
     --data-urlencode "filter_groups=$filters"
   ```

   Expect `event: connected` within a few seconds.

2. In the first terminal, run step 4 again.

   Expect `event: event` in the second terminal, with the new address in its data.

3. Stop the subscription with Ctrl+C.

The subscription request uses these fields:

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `event_type` | String | Yes | Event to receive. Storage publishes `omni.storage.created` and `omni.storage.deleted`. |
| `filters[].filter_type` | String | Yes | `starts_with_greedy` matches every address below the prefix. |
| `filters[].resource_id` | String | Yes | Resource address prefix to match. |

If no event arrives within a minute, the deployment is not delivering Storage events; the operator can trace them with [Verify delivery](full/notifications.md#verify-delivery). A durable subscription that survives disconnects is described in the [Notifications API](../../notifications/api/README.md).

## Step 7: Connect Kit and Storage Navigator

You now have a working token, catalog and Storage endpoint. Use the same Discovery URL in the clients NVIDIA provides:

- **Kit-based applications** connect through the Omniverse Client Library. Follow [Testing in Kit](full/kit-testing.md) and open the address from step 4.
- **Storage Navigator** is the browser client. Deploy it with [Storage Navigator](full/navigator.md) and sign in through the `navigator` client registration from step 1.
- **Your own service** repeats steps 2 to 6 in its language. The [Storage API](../../storage/api/README.md) and [Notifications API](../../notifications/api/README.md) directories hold the OpenAPI and protocol buffer files to generate clients from.

## Clean up

Delete the test file and the local files that hold credentials:

```bash
# Run in the first Bash terminal.
curl -q --config auth.curl -fsS -X DELETE "$STORAGE_REST/v1beta/fileobject/by-address/$encoded" -o /dev/null
rm -f auth.curl auth-config.json catalog.json cube.usda
unset TOKEN
```

Expect no output and exit status zero.

## Troubleshooting

| Error text | Step | Cause and fix |
| --- | --- | --- |
| `curl: (60) SSL certificate problem: unable to get local issuer certificate` | Any | The host does not trust the deployment's certificate. Install its certificate authority. |
| `curl: (22) The requested URL returned error: 401` | 3, 4, 6 | The token is missing, expired or for another audience. Repeat step 2 and check `API_SCOPE`. |
| `curl: (22) The requested URL returned error: 403` | 4, 6 | The principal has no permission on the test folder. Ask the operator for a [policy](full/permissions.md). |
| `curl: (22) The requested URL returned error: 404` | 4 | The address was not percent-encoded, or the object does not exist. |
| `Code: Unauthenticated` | 5 | The gRPC call carried no valid token. Repeat step 2. |
| `invalid_client` in the token response | 2 | Wrong client ID or secret. |

For other failures, see [Troubleshooting](full/troubleshooting.md) and [Known issues](../overview/known-issues.md).
