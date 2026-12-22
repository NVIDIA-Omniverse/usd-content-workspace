<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Authentication

Install the Envoy auth extension before creating client-facing routes. It validates access tokens; the [Permission Service](permissions.md) separately decides which files and directory records each identity can access.

| Term | Meaning on This Page |
| --- | --- |
| Contour | Kubernetes ingress controller used by this stack; its HTTPProxy routes front the services. |
| Envoy | Proxy that Contour runs; it sends each protected request to the auth extension before forwarding it. |
| Auth extension | The `envoy-auth-extension` chart and service. You [configure the auth extension](#configure-the-validator) and then [install the auth extension](#install-the-validator). |
| ExtensionService | Contour custom resource (`extensionservices.projectcontour.io`) that registers the auth extension with Envoy. Routes reference it by name. |
| JWT | JSON Web Token: the signed access token whose `aud` (audience), `iss` (issuer), and `oid` (directory object ID) claims are checked. |
| Microsoft Graph | Microsoft's directory API. [User Info](userinfo.md) calls it with its own token; that token is never a stack API token. |
| [Auto Discovery operator](discovery.md) | Service catalog that also publishes the client sign-in settings (`openId.clientRegistrations`). |
| OpenID Connect | Identity layer on OAuth 2.0 ([OpenID Connect Core 1.0](https://openid.net/specs/openid-connect-core-1_0.html)). Each tenant publishes its issuer and signing-key locations in a metadata document at `/.well-known/openid-configuration`. |
| Delegated API permission | A scope that the API app registration exposes (for example `access_as_user`) and grants to the browser client, so the client can request API tokens for the signed-in user. |

## Before You Begin

Use this repository's source snapshot and matching source-built images. Complete [Requirements](requirements.md), work from the repository root, and set `VALUES` to the private values directory in each terminal. These commands use namespace `storage-apis` and the image override `$VALUES/images/auth.yaml`.

Your cluster needs outbound access to your identity provider's metadata and signing-key endpoints. Install Contour's controller and custom resource definitions before creating the extension. Complete [route preparation](ingress.md#prepare-routes) and keep application services internal until the Permission Service is ready.

## Register the API and Its Clients

Before you begin this section, you need permission to create app registrations and grant API permissions in your Microsoft Entra ID tenant.

Use the [Entra registration instructions](../../../permissions/reference/permission-service/docs/service/docs/authentication.md#configuring-microsoft-entra-id) to create an API app registration and a separate browser client registration. Grant the browser the required delegated API permission. Configure its redirect URI for the browser application you will use.

Record these identifiers for the supplied values files. The example GUIDs are fictitious identifiers, not credentials:

| Example Identifier | Replace With | Used By |
| --- | --- | --- |
| `11111111-1111-4111-8111-111111111111` | Your Entra tenant ID. | Metadata URL and issuer in the auth extension and the Permission Service; directory lookup. |
| `22222222-2222-4222-8222-222222222222` | API app's application/client ID. | Accepted token audience and client API scope. |
| `33333333-3333-4333-8333-333333333333` | Browser app's application/client ID. | The Auto Discovery operator's client registration. |
| `44444444-4444-4444-8444-444444444444` | Test writer's directory object ID. | Storage and directory policies. |
| `55555555-5555-4555-8555-555555555555` | Test reader's directory object ID. | Read-only Storage and directory policies. |
| `66666666-6666-4666-8666-666666666666` | Designated policy administrator's directory object ID. | Policy administration grants. |
| `77777777-7777-4777-8777-777777777777` | Separate Graph reader app's application/client ID. | [User Info](userinfo.md), not the stack API audience. |

The auth extension's audience is the API app ID, not the browser client ID. Use the `oid` claim for policy principal IDs so the same directory identity is recognized across applications. The Graph reader's token targets Microsoft Graph and must not be accepted as a stack API token.

Check that the tenant ID is correct by fetching its OpenID Connect metadata. Set `TENANT_ID` to your Entra tenant ID first:

```bash
# Run in a Bash terminal.
curl -fsS "https://login.microsoftonline.com/${TENANT_ID:?Set TENANT_ID to your Entra tenant ID}/v2.0/.well-known/openid-configuration" \
  | grep -o '"issuer":"[^"]*"'
```

Success: the command prints `"issuer":"https://login.microsoftonline.com/<your-tenant-id>/v2.0"`; use that exact value as the issuer. In the API app registration, the browser client must be listed with the delegated permission you granted. Tokens issued for the API are tested end to end later, in [Ingress Access: Prepare Private Client Credentials](ingress.md#prepare-private-client-credentials).

If this fails: curl prints `curl: (22) The requested URL returned error: 400` when the tenant ID is wrong or the tenant does not exist (without `-f`, the response body contains `AADSTS90002: Tenant '<tenant-id>' not found`); correct the tenant ID. If the browser client has no delegated permission, sign-in later fails to obtain an API token; add the permission on the browser registration and grant consent.

## Configure the Validator

Before you begin this section, the Entra registrations from [Register the API and Its Clients](#register-the-api-and-its-clients) must exist and you must have recorded the tenant ID and API app ID.

Edit the copy of [auth.yaml](values/auth.yaml) in `$VALUES`. Replace its tenant and API IDs. Use the same values in [permissions.yaml](values/permissions.yaml) (fields listed in [Permissions: Configure Identity and Policies](permissions.md#configure-identity-and-policies)) and [discovery-auth.yaml](values/discovery-auth.yaml) (fields listed in [Ingress Access: Prepare Routes](ingress.md#prepare-routes)).

The source chart accepts these settings:

| Field | Type | Required Here | Allowed Value or Meaning |
| --- | --- | --- | --- |
| `openId.openIdConfigurationUri` | String URL | Yes | Tenant's HTTPS OpenID Connect metadata URL. |
| `openId.tokenVerificationType` | String | Yes | `jwt` for this Entra path. |
| `openId.allowedJwtAudience` | Array of strings | Yes | Nonempty list containing the API app ID accepted in `aud`. |
| `openId.allowedJwtIssuers` | Array of strings | Yes | Exact tenant issuer accepted in `iss`. Empty disables issuer matching. |
| `openId.principalIdClaim` | String | Yes | `oid` for this path. |
| `extensionService.name` | String | Yes | `auth-extension`; ingress references this resource name. |

The [chart defaults](../../../permissions/reference/envoy-auth-extension/helm/values.yaml) describe additional settings. Do not pass the Auto Discovery operator's `openId.clientRegistrations` to this source chart. It rejects that removed key, `openId.additionalJwtAudience`, and `openId.jwtIssuers`.

Render the local chart and inspect its configuration before installation:

```bash
# Run in a Bash terminal.
: "${VALUES:?Set VALUES as described in Requirements}"
helm template envoy-auth-extension permissions/reference/envoy-auth-extension/helm \
  -n storage-apis -f "$VALUES/auth.yaml" -f "$VALUES/images/auth.yaml" \
  > "$VALUES/auth-rendered.yaml"
```

Success: the command prints nothing, exits with status 0 and writes `$VALUES/auth-rendered.yaml`.

Confirm that the rendered `auth-extension` resource is in `storage-apis`, the auth extension has your API audience and tenant issuer, and the image matches your build. This check does not contact the identity provider:

```bash
# Run in a Bash terminal.
grep -E 'jwt_audience|jwt_issuers|principal_id_claim|image:' "$VALUES/auth-rendered.yaml"
```

Success: `jwt_audience = ["<api-app-id>"]`, `jwt_issuers = ["https://login.microsoftonline.com/<tenant-id>/v2.0"]`, `principal_id_claim = "oid"`, and an `image:` line naming your build.

The chart's ConfigMap template renders these keys from the chart fields in the [auth extension settings table](#configure-the-validator):

| Rendered key | Type | Source chart field | Meaning |
| --- | --- | --- | --- |
| `jwt_audience` | Array of strings | `openId.allowedJwtAudience` | Accepted `aud` values. |
| `jwt_issuers` | Array of strings | `openId.allowedJwtIssuers` | Accepted `iss` values; omitted when the field is empty. |
| `principal_id_claim` | String | `openId.principalIdClaim` | Claim used as the caller's principal ID. |


## Install the Validator

Before you begin this section, the [auth extension render check](#configure-the-validator) must pass.

1. Install the same values:

   ```bash
   # Run in a Bash terminal.
   helm upgrade --install envoy-auth-extension permissions/reference/envoy-auth-extension/helm \
     -n storage-apis -f "$VALUES/auth.yaml" -f "$VALUES/images/auth.yaml" --wait
   ```

   Success: Helm prints `STATUS: deployed`.

2. Check the ExtensionService:

   ```bash
   # Run in a Bash terminal.
   kubectl -n storage-apis get extensionservice auth-extension
   ```

   Success: one row named `auth-extension`.

3. Check the extension pods:

   ```bash
   # Run in a Bash terminal.
   kubectl -n storage-apis get pods -l app.kubernetes.io/instance=envoy-auth-extension
   ```

   Success: every pod shows `Running` with all containers ready.

If any step fails, use [Recover From a Failure](#recover-from-a-failure). Complete [User Info](userinfo.md) and [Permissions](permissions.md), then run the authenticated and anonymous checks in [Ingress Access](ingress.md). A ready pod alone does not establish token validation.

## Recover From a Failure

| Symptom | Action |
| --- | --- |
| Helm fails with `openId.clientRegistrations was removed, use openId.allowedJwtAudience instead` (or the same message for `additionalJwtAudience` or `jwtIssuers`). | Remove client-registration settings from this overlay; configure `allowedJwtAudience` and `allowedJwtIssuers`. Keep the Auto Discovery operator's client registration separate. |
| Kubernetes reports `ImagePullBackOff`. | Check the image override, registry access, and namespace pull Secret. Rebuild or publish the intended image before retrying. |
| A valid-looking token receives `401 Unauthorized`. | Compare its audience, issuer, expiry, and principal claim locally with the configured values; confirm it targets this API, not Graph. Do not print or upload the token. |
| Extension logs show `Failed to get JWKs` (signing keys) or `OpenID configuration failed with HTTP`. | Check cluster egress, DNS, TLS trust, and the tenant metadata URL. Retain validation while correcting connectivity. |

The [authentication reference](../../../skills/usd-content-workspace-expert/references/deploy-permissions-and-auth-oidc-and-token-audiences.md) covers additional claim rules and service identities.
