<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# User Info Service

Connect Microsoft Graph directory records to the User Info API. Clients can resolve the same user and group IDs that your permission policies use; your OpenID Connect provider remains responsible for sign-in.

## Before You Begin

Complete [Authentication](authentication.md). Work from the repository root with `VALUES` from [Requirements](requirements.md), namespace `storage-apis`, and the matching image override `$VALUES/images/userinfo.yaml`.

Provision a separate Graph reader app and PostgreSQL database for the directory cache. Grant the Graph app the documented application permissions with administrator consent: `User.Read.All` and `Group.Read.All`, plus `GroupMember.Read.All` for this example's membership synchronization. Consult the [identity-provider contract](../../../user-identity/reference/microsoft-graph-userinfo-service/docs/service/docs/identity-provider.md) before using a different scope or workload identity.

Create these Secrets in `storage-apis` through your secret-management workflow:

| Secret | Required Key | Purpose |
| --- | --- | --- |
| `userinfo-graph` | `client-secret` | Graph reader app credential. |
| `userinfo-db` | `password` | PostgreSQL cache credential. |
| `userinfo-tls` | `tls.crt`, `tls.key` | Ingress certificate covering the chosen REST and gRPC hostnames; used later. |

Keep credential values outside Helm files and shell history. The Graph reader's app is separate from the API and browser registrations.

## Configure the Directory

Edit `$VALUES/userinfo.yaml`, copied from [userinfo.yaml](values/userinfo.yaml). Replace the tenant, Graph app, database, and domain examples. Keep ingress disabled until [Ingress Access](ingress.md) enables the protected routes.

The overlay uses these fields:

| Field | Type | Required Here | Allowed Value or Meaning |
| --- | --- | --- | --- |
| `providers.entra.tenantId` | String | Yes | Directory tenant ID. |
| `providers.entra.clientId` | String | Yes | Separate Graph app's application/client ID. |
| `providers.entra.authMode` | String | Yes | `client-secret` in this example; workload identity has separate prerequisites. |
| `providers.entra.clientSecret.secretRef.name`, `.key` | Strings | Yes | Existing Secret name and credential key. |
| `providers.cache.enabled` | Boolean | Yes | `true`; use the synchronized directory cache. |
| `providers.cache.memberships.enabled` | Boolean | Yes | `true` for the membership checks in this guide. |
| `providers.cache.postgres.enabled` | Boolean | Yes | `true`. |
| `providers.cache.postgres.host`, `.dbname`, `.user` | Strings | Yes | Reachable PostgreSQL host, database, and user. |
| `providers.cache.postgres.port` | Integer | Yes | Database port, normally `5432`. |
| `providers.cache.postgres.sslMode` | String | Yes | `require` in this example; configure certificate verification for your database policy. |
| `providers.cache.postgres.password.secretRef.name`, `.key` | Strings | Yes | Existing database credential Secret and password key. |
| `permission.enabled` | Boolean | Yes | `true`; directory operations use the Permission Service. |
| `permission.url` | String URL | Yes | `http://permission-service:3000/` in this namespace. |
| `permission.serviceName` | String | Yes | `userinfo`; must match the policy metadata. |
| `httpProxy.enabled` | Boolean | Yes | `false` during setup; [Ingress Access](ingress.md) enables it. |
| `httpProxy.fqdn.host`, `.domain` | Strings | Yes | REST hostname parts; the chart also emits a `grpc.` hostname. |
| `httpProxy.tls.enabled`, `.secretName` | Boolean, string | Yes | `true` and the existing TLS Secret name. |
| `httpProxy.authExtension.enabled` | Boolean | Yes | `true`; both routes must validate callers. |
| `httpProxy.authExtension.extensionRef.name`, `.namespace` | Strings | Yes | `auth-extension` in `storage-apis`. |

The [chart defaults](../../../user-identity/reference/microsoft-graph-userinfo-service/helm/microsoft-graph-userinfo-service/values.yaml) describe cache intervals, scoping, and other options. The service's `/users/me` operation relies on gateway authentication; it does not independently verify the token's signature. Prevent callers from bypassing the gateway through direct access to the reader.

## Install the Directory Service

With the Graph consent, database, and Secrets ready, render and install:

```bash
# Run in a Bash terminal.
: "${VALUES:?Set VALUES as described in Requirements}"
helm template userinfo-service \
  user-identity/reference/microsoft-graph-userinfo-service/helm/microsoft-graph-userinfo-service \
  -n storage-apis -f "$VALUES/userinfo.yaml" -f "$VALUES/images/userinfo.yaml" \
  > "$VALUES/userinfo-rendered.yaml"
helm upgrade --install userinfo-service \
  user-identity/reference/microsoft-graph-userinfo-service/helm/microsoft-graph-userinfo-service \
  -n storage-apis -f "$VALUES/userinfo.yaml" -f "$VALUES/images/userinfo.yaml" --wait
kubectl -n storage-apis get pods -l app.kubernetes.io/instance=userinfo-service
```

Expect ready reader and writer pods with the intended image. Inspect the writer's synchronization status before expecting directory results. Complete [Permissions](permissions.md) before testing protected directory queries; until then those requests cannot complete their authorization check.

## Verify Identity and Membership

After [Ingress Access](ingress.md) is complete, choose a test user with a known direct group membership. Obtain an API-audience access token through your configured client. Use the [private curl configuration](ingress.md#prepare-private-client-credentials) for that user. Set `AUTH_CONFIG` to that file path and `USERINFO_URL` to the HTTPS REST base URL; do not place the token in the command line.

```bash
# Run in a Bash terminal.
: "${AUTH_CONFIG:?Set the path of your private curl authentication configuration}"
: "${USERINFO_URL:?Set the external User Info HTTPS base URL}"
curl -q --config "$AUTH_CONFIG" -fsS "${USERINFO_URL%/}/api/v1beta/users/me"
```

Expect the current user's record with `id` equal to the token's `oid`. A successful current-user lookup alone does not verify permission checks because this endpoint is exempt from them.

Set `USER_ID` and `GROUP_ID` to that directory user's and group's IDs, then check both directions:

```bash
# Run in a Bash terminal.
: "${USER_ID:?Set the known directory user ID}"
: "${GROUP_ID:?Set the known directory group ID}"
curl -q --config "$AUTH_CONFIG" -fsS "${USERINFO_URL%/}/api/v1beta/users/$USER_ID/groups"
curl -q --config "$AUTH_CONFIG" -fsS "${USERINFO_URL%/}/api/v1beta/groups/$GROUP_ID/users"
```

The paginated `items` arrays should include the known group and user respectively. Follow pagination when the first page does not contain the expected record. The [User Info API reference](../../../user-identity/api/README.md) defines complete record and pagination schemas; the [conformance suite](../../../user-identity/conformance/README.md) checks the contract.

## Recover From a Failure

| Exact Error or Symptom | Action |
| --- | --- |
| `CreateContainerConfigError` | Check Secret names, keys, and namespace. |
| Graph returns `403 Forbidden`. | Check application permissions and administrator consent for the Graph reader app, not the browser app. |
| Graph returns `429 Too Many Requests`. | Inspect synchronization retry/backoff and directory scoping in the [identity-provider guide](../../../user-identity/reference/microsoft-graph-userinfo-service/docs/service/docs/identity-provider.md). |
| Current user resolves, but a directory list is denied. | Check the Permission Service endpoint and `userinfo` grants. Current-user access does not exercise those grants. |
| Membership is absent after synchronization. | Confirm membership synchronization is enabled, the test is direct membership, required consent exists, and pagination was followed. |
| Directory reads fail while Permission Service is unavailable. | Restore that dependency; do not disable authorization to make the check pass. |

Use [directory synchronization](../../../user-identity/reference/microsoft-graph-userinfo-service/docs/service/docs/directory-synchronization.md) to distinguish sync delay from missing access.

## Optional developer checks

Use these checks to test directory behavior locally without connecting to your tenant.

### Test the service from source

The [optional kind lab](lab.md#test-directory-lookups) includes a local reader check. The service also includes library tests for directory, cache and transport behavior. From the workspace root with the [native dependencies](../user-identity.md#before-you-begin), run the following command.

```bash
# Run in a Bash terminal.
(
  set -e
  cd user-identity/reference/microsoft-graph-userinfo-service
  cargo test --locked -p microsoft-graph-userinfo-service --lib
)
```

Expect `test result: ok` and zero failures. If `openssl-sys` fails, check `pkg-config --modversion openssl` and install the development headers for your build host. Local tests cannot verify your tenant's Graph consent.
