<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Permissions Service

Use the Permission Service to apply resource policies to authenticated callers. Policies are written in [Cedar](../../../skills/usd-content-workspace-expert/references/deploy-permissions-and-auth-cedar-policies.md), a policy language in which each `permit(principal, action, resource)` statement grants one identity one action on a resource. This path gives one test identity read/write access and another read-only access to a dedicated Storage prefix.

## Before You Begin

Complete [Authentication](authentication.md). Work from the repository root with `VALUES` from [Requirements](requirements.md), namespace `storage-apis`, and the matching source-built image override `$VALUES/images/permissions.yaml`.

Prepare a PostgreSQL database reachable from the cluster and an external Kubernetes Secret named `permission-service-secret`. The chart does not create this Secret. Create credentials through your existing secret-management workflow, not in the values file.

| Secret Key | Type | Required | Meaning |
| --- | --- | --- | --- |
| `POSTGRES_PASSWORD` | String | Yes | Database password; mounted at `/etc/secrets/POSTGRES_PASSWORD`. |
| `POSTGRES_USER` | String | Only when `database.postgres.user` is empty | Database user name. The supplied overlay sets `database.postgres.user`, so this key is not read. |

Check that the Secret exists before installing:

```bash
# Run in a Bash terminal.
kubectl -n storage-apis get secret permission-service-secret
```

## Configure Identity and Policies

Before you begin this section, record the identifiers from [Authentication: Register the API and Its Clients](authentication.md#register-the-api-and-its-clients) and know the canonical Storage address (the bucket or container URL plus prefix) your clients will use.

Edit `$VALUES/permissions.yaml`, copied from [permissions.yaml](values/permissions.yaml). Replace the tenant, API, administrator, writer, and reader identifiers according to [Authentication](authentication.md#register-the-api-and-its-clients). Replace `https://workspace-demo.s3.us-west-2.amazonaws.com/Projects/` with the exact canonical Storage address prefix the clients will use.

The overlay contains a separate grant for each action. The administrator receives the five policy-management actions: `permissions:view`, `permissions:edit`, `permissions:meta:read`, `permissions:meta:write`, and `permissions:diagnostics`. The writer receives `storage-service:read` and `storage-service:write`; the reader receives only `storage-service:read`. Both test users can read directory data through [User Info](userinfo.md) (the eight `userinfo:` read actions). Review that directory grant before using real users.

These fields configure the example:

| Field | Type | Required Here | Allowed Value or Meaning |
| --- | --- | --- | --- |
| `openId.enabled` | Boolean | Yes | `true`; the Permission Service validates callers itself. |
| `openId.openIdConfigurationUri` | String URL | Yes | Same metadata URL as the [auth extension](authentication.md#configure-the-validator). |
| `openId.tokenVerificationType` | String | Yes | `jwt`. |
| `openId.allowedJwtAudience` | Array of strings | Yes | Same API audience as the auth extension. |
| `openId.allowedJwtIssuers` | Array of strings | Yes | Same tenant issuer as the auth extension. |
| `openId.principalIdClaim` | String | Yes | `oid`; policies use directory object IDs. |
| `openId.principalGroupsClaim` | String | No | `groups`; only needed by policies that use group membership. |
| `database.type` | String | Yes | `postgres` for mutable policies. `config-file` is a read-only alternative. |
| `database.postgres.host`, `.user`, `.dbname` | Strings | Yes | Reachable database host, configured user, and existing database name. |
| `database.postgres.port` | Integer | Yes | PostgreSQL port, normally `5432`. |
| `database.postgres.sslMode` | String | Yes | `require` in this example; consult the database configuration for certificate verification. |
| `database.postgres.secretRef.name` | String | Yes | Name of the existing database credential Secret. |
| `database.init.policies` | Array of objects | Yes | Each object contains one Cedar statement in string `policy`; optional integer `order` and string `comment`. |
| `database.init.services` | Array of objects | Yes | Service names, action arrays, and resource-type metadata described in [service metadata](../../../permissions/reference/permission-service/docs/service/docs/deployment.md#setting-up-service-metadata). |
| `replicaCount` | Integer | Yes | `1` here; multiple replicas require notification invalidation configuration. |

The supplied metadata retains the chart's Storage and notification records and adds User Info actions. Helm replaces lists rather than appending them: preserve every service record your deployment needs when changing this list. Never seed an unconstrained `permit(principal, action, resource);` policy for a shared deployment.

Check the seeded policies before installation:

```bash
# Run in a Bash terminal.
: "${VALUES:?Set VALUES as described in Requirements}"
helm template permission-service permissions/reference/permission-service/helm/permission-service \
  -n storage-apis -f "$VALUES/permissions.yaml" | grep -c 'permit(principal'
```

Success: `24` with the supplied overlay (5 administrator, 3 Storage, and 16 User Info grants). A different number means a grant was added or lost; Helm fails instead if the values are invalid.

## Install and Check Policies

Before you begin this section, the database and the `permission-service-secret` Secret must exist, and the policy count check in [Configure Identity and Policies](#configure-identity-and-policies) must pass.

1. Render the source chart:

   ```bash
   # Run in a Bash terminal.
   : "${VALUES:?Set VALUES as described in Requirements}"
   helm template permission-service permissions/reference/permission-service/helm/permission-service \
     -n storage-apis -f "$VALUES/permissions.yaml" -f "$VALUES/images/permissions.yaml" \
     > "$VALUES/permissions-rendered.yaml"
   ```

   Success: the command exits 0. The rendered configuration must enable authentication, contain the intended audience and issuer, and reference the existing credential Secret.

2. Install the chart:

   ```bash
   # Run in a Bash terminal.
   helm upgrade --install permission-service permissions/reference/permission-service/helm/permission-service \
     -n storage-apis -f "$VALUES/permissions.yaml" -f "$VALUES/images/permissions.yaml" --wait
   ```

   Success: Helm prints `STATUS: deployed`.

3. Check the pods:

   ```bash
   # Run in a Bash terminal.
   kubectl -n storage-apis get pods -l app.kubernetes.io/instance=permission-service
   ```

   Success: ready pods with the configured image.
 For an existing database, inspect current policies as well as the seed; an old broad grant can invalidate a read-only test.

## Enable Storage Enforcement

Before you begin this section, the Permission Service pods from [Install and Check Policies](#install-and-check-policies) must be ready.

Return to [Apply Protected Routes](ingress.md#apply-protected-routes) now. That step merges [storage-auth.yaml](values/storage-auth.yaml) into the Storage deployment. It enables `config.permissions.enabled` and sets `config.permissions.client.grpc.endpoint` to `http://permission-service:3010`.

When the protected routes are applied and ingress is ready, [prepare private client credentials](ingress.md#prepare-private-client-credentials). Use two separate browser sessions or private client token configurations for the writer and reader. Apply these acceptance checks to a disposable file under the configured policy prefix:

| Identity and Action | Expected Result |
| --- | --- |
| Writer uploads a file, then downloads it. | Downloaded bytes equal the upload. |
| Reader downloads that file. | The same bytes are returned. |
| Reader attempts to replace the file. | The operation is denied. A writer download confirms the original bytes remain. |
| An authenticated identity without a grant reads the file. | The operation is denied; no file bytes are returned. |

Use the [Storage validation workflow](../../../skills/usd-content-workspace-expert/references/deploy-production-stack-validation.md) and [integration tests](integration-tests.md). A successful token check proves authentication; these allowed/denied pairs establish authorization for the tested resource.

After the access checks pass, [verify directory membership and finish setup](ingress.md#verify-two-identities).

## Recover From a Failure

| Exact Error or Symptom | Action |
| --- | --- |
| `Failed to initialize authentication: JWT audience is not specified` | Populate `openId.allowedJwtAudience`; the removed keys `openId.clientRegistrations`, `openId.additionalJwtAudience`, and `openId.jwtIssuers` do not configure this source chart. |
| `CreateContainerConfigError` after installation | Check that the referenced database Secret and required keys exist in `storage-apis`. |
| `401 Unauthorized` | Check token audience, issuer, expiry, and connectivity to the OpenID Connect provider before changing policies. |
| `Permission denied` or an unexpected `deny` decision | Compare `oid`, the action service/name, and the canonical address with the policy. Use an authorized administrator's [diagnostics](../../../permissions/reference/permission-service/docs/service/docs/diagnostics.md). |
| `501 Not Implemented` from a policy write | Check `database.type`; config-file mode is read-only. Use PostgreSQL for mutable policy administration. |
| A revoked grant still allows access (no error is returned) | Authorization decisions are cached for `config.evaluationCacheTtl` (chart default `15min`). Wait for that lifetime, or test with the expected cache behavior rather than assuming immediate propagation. |

Before adding replicas, configure the [notification invalidation path](../../../permissions/reference/permission-service/docs/service/docs/notifications.md). The [policy guide](../../../skills/usd-content-workspace-expert/references/deploy-permissions-and-auth-cedar-policies.md) explains evaluation order, directory actions, and scoped administration.
