<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Storage Navigator and Permission UI

Use **Storage Navigator** to browse, upload and download assets. Use **Permission UI** to administer policies. Deploy each application with its own browser origin and sign-in redirect URI.

The [experimental USD Search deployment](usd-search.md) has a separate gateway check. This Navigator build requires an external `usdsearch` endpoint at `v3` to display search controls: a REST endpoint named `usdsearch` with version `v3` in the external [Discovery](discovery.md) catalog. Folder browsing works independently.

| Catalog field | Type | Required for search controls | Value |
| --- | --- | --- | --- |
| `services[].rest.endpoints[].name` | String | Yes | `usdsearch` |
| `services[].rest.endpoints[].versions.v3` | Object | Yes | Present. Navigator accepts no other `usdsearch` version. |

Navigator finds `usdsearch` only in the v2 catalog. If it falls back to the v1 catalog, it shows no search controls. Source: the API registry in [useServiceApi.ts](../../../examples/navigator-ui/src/hooks/useServiceApi.ts).

| Term | Meaning |
| --- | --- |
| `VALUES` | Your private copy of the example values directory, from [Prepare the values directory](requirements.md#prepare-the-values-directory). |
| auth-config | The public Discovery route `/api/v1/auth-config` that tells browser clients how to sign in. See [Check Sign-In Bootstrap and Enforcement](ingress.md#check-sign-in-bootstrap-and-enforcement). |
| User Info | The directory lookup service from [User Info](userinfo.md). |
| Discovery | The service catalog that Navigator reads first. See [Discovery Service](discovery.md). |
| Contour | The Kubernetes ingress controller that publishes each application through an HTTPProxy route. See [Authentication](authentication.md). |
| ExtensionService | The Contour resource that registers the auth extension with Envoy. Protected routes name it in `extensionRef`. |
| Writer, reader | The two test identities from [Permissions](permissions.md#configure-identity-and-policies). The writer has `storage-service:read` and `storage-service:write`; the reader has only `storage-service:read`. |
| CORS | Cross-Origin Resource Sharing: the rules on an API or bucket that allow a browser page from another origin to call it. |
| `connect-src` | The content security policy directive that lists the hosts the browser application may connect to. |

## Before you begin

Build [both frontend images](build.md#build-the-rest-of-the-workspace) and [publish them to your registry](build.md#move-images-to-a-shared-cluster). Complete [Ingress Access](ingress.md) and check the external catalog as a writer. Use namespace `storage-apis`, the private test kubeconfig and the copied `VALUES` files. Reserve DNS names and TLS Secrets for the browser applications and the Permission Service.

Register `https://navigator.example.com/openid` and `https://policies.example.com/openid` with your actual domains as browser redirect URIs. Configure exact permitted origins on the APIs and the object store. Include the storage redirect hosts in the browser's content security policy. See [browser configuration](../../../skills/usd-content-workspace-expert/references/deploy-navigator.md#prerequisites).

| Field | Type | Required here | Value and purpose |
| --- | --- | --- | --- |
| `config.defaultDiscovery` | URL string | Navigator | External Discovery HTTPS base URL without a catalog path. |
| `config.csp` | String | For a restricted browser policy | Allow connections to the provider, APIs and object hosts used for transfers. |
| `config.endpoints.backend` | URL string | Permission UI | Protected Permission Service REST endpoint. |
| `userService.endpoint` | URL string | Directory lookup | Protected User Info REST endpoint. |
| `openId.clientRegistrations` | Array of objects | Permission UI | Browser client `name`, `clientId` and `scope` strings from [Authentication](authentication.md). |
| `httpProxy.enabled` | Boolean | Yes | `true` publishes the application or API through Contour. |
| `httpProxy.fqdn.host`, `.domain` | Strings | Yes | Hostname prefix and domain, for example `navigator`, `policies` or `permissions` on your domain. |
| `httpProxy.tls.secretName` | String | Yes | Existing TLS Secret for that hostname. |
| `httpProxy.authExtension.enabled`, `.extensionRef` | Boolean, object | Permission Service route | `true` and the `auth-extension` ExtensionService in `storage-apis`, as in [permissions-route.yaml](values/permissions-route.yaml). |

The fields of `permissions.yaml` are described in [Configure Identity and Policies](permissions.md#configure-identity-and-policies).

## Deploy Navigator

Edit `$VALUES/navigator.yaml` from [the example](values/navigator.yaml). From the repository root, run the following commands.

```bash
# Run in a Bash terminal.
helm upgrade --install storage-navigator examples/navigator-ui/helm/storage-navigator \
  -n storage-apis -f "$VALUES/navigator.yaml" -f "$VALUES/images/navigator.yaml" --wait
kubectl -n storage-apis get service storage-navigator
```

Expect a deployed release and a Service on 8080. If Helm stops with `context deadline exceeded` or the pod reports `ImagePullBackOff`, use [Connect to Kubernetes](troubleshooting.md#connect-to-kubernetes) or [Build and load images](troubleshooting.md#build-and-load-images). Open your Navigator HTTPS URL. Check the Discovery connection in the browser network panel. Navigator requests the catalog at the compatibility alias `/api/v2/services`, which returns the same response as `/api/v2beta/services`. An HTML response proves only that the web server is serving files.

1. Sign in as the writer. The test folder should appear.
2. Upload a new file to the test folder. Expect the file to appear in the folder listing.
3. Download the file to a different directory. Expect the browser to report a completed download.
4. Compare it to the original with `cmp`. Expect a zero exit status.
5. Sign in as the reader in another browser profile. Expect the test folder to appear.
6. Open the same file. Expect the original content.
7. Try to replace the file. Expect an access denial and unchanged content. If the replace succeeds, stop: the reader has write access. Compare the reader's policies with the [expected grants](permissions.md#enable-storage-enforcement) and restore the original file as the writer.

Navigator signs in with the `navigator` client from auth-config, or with `default` when no `navigator` entry exists. Its redirect URI is the Navigator origin followed by `/openid`.

| auth-config field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `clients.navigator.client_id` | String | No, falls back to `clients.default.client_id` | Browser client ID that Navigator uses. |
| `clients.navigator.scope` | String | No, falls back to `clients.default.scope` | Scope that Navigator requests. |

Source: `getClientInfo` and `getRedirectUri` in [auth.ts](../../../examples/navigator-ui/src/services/auth.ts). All auth-config fields are listed in [Check Sign-In Bootstrap and Enforcement](ingress.md#check-sign-in-bootstrap-and-enforcement).

| Symptom | Cause | Fix |
| --- | --- | --- |
| Sign-in returns to the sign-in page repeatedly. | The redirect URI or client registration does not match. | Compare the redirect URI and the `navigator` or `default` client in auth-config. |
| The browser console shows `Client "navigator" or the default client is not found in Discovery API.` | auth-config has neither a `navigator` nor a `default` client. | Add the client registration to the Discovery values, as in [Authentication](authentication.md#register-the-api-and-its-clients). |
| The browser console shows `Discovery v2 is not used: the probe of` followed by the catalog URL and `falling back to v1`. | The `/api/v2/services` request failed, for example with `HTTP 401` or an HTML response. | Check `config.defaultDiscovery` and the Discovery route in [Ingress Access](ingress.md). |
| Uploads or downloads fail only in the browser, while curl transfers work. | A missing CORS rule or `connect-src` host. | Inspect the failing origin, the bucket CORS rule and `connect-src`. Avoid including signed URLs in reports. |

## Deploy Permission UI

Complete [Permissions](permissions.md) first. Replace the route, TLS and identity placeholders in [permissions-route.yaml](values/permissions-route.yaml) and [permission-ui.yaml](values/permission-ui.yaml). Keep the seeded policy settings when adding the protected API route.

1. Upgrade the Permission Service with the protected route:

   ```bash
   # Run in a Bash terminal.
   helm upgrade --install permission-service permissions/reference/permission-service/helm/permission-service \
     -n storage-apis -f "$VALUES/permissions.yaml" -f "$VALUES/permissions-route.yaml" \
     -f "$VALUES/images/permissions.yaml" --wait
   ```

   Success: `STATUS: deployed`. If it fails, use [Permissions recovery](permissions.md#recover-from-a-failure).

2. Install Permission UI:

   ```bash
   # Run in a Bash terminal.
   helm upgrade --install permission-ui permissions/reference/permission-ui/helm/permission-ui \
     -n storage-apis -f "$VALUES/permission-ui.yaml" -f "$VALUES/images/permission-ui.yaml" --wait
   ```

   Success: `STATUS: deployed`. If Helm stops with `context deadline exceeded`, use [Connect to Kubernetes](troubleshooting.md#connect-to-kubernetes).

3. Check the routes:

   ```bash
   # Run in a Bash terminal.
   kubectl -n storage-apis get httpproxy
   ```

   Success: the routes for the Permission Service and Permission UI show STATUS `valid`. If a route is `invalid`, its status description names the problem; check the TLS Secret name and `extensionRef`.

Open the policies hostname as the designated policy administrator. Inspect the test folder policy and compare it with the [expected grants](permissions.md#enable-storage-enforcement). Verify that an ordinary reader cannot edit policy. For `403 Forbidden` during directory lookup, check the administrator's separate User Info actions. Policy administration alone grants no directory access.

## Build the command-line client

For headless clients, use [Navigator CLI](../../../examples/navigator-cli/README.md). From the repository root, use Node.js 24 and npm. No global installation is necessary.

1. Install the locked dependencies:

   ```bash
   # Run in a Bash terminal from the repository root.
   (cd examples/navigator-cli && npm ci)
   ```

   Success: exit status 0. If npm cannot reach its registry, check your npm registry configuration and proxy.

2. Build the client:

   ```bash
   # Run in a Bash terminal from the repository root.
   (cd examples/navigator-cli && npm run build)
   ```

   Success: exit status 0 and a `dist/index.js` file.

3. Print the help:

   ```bash
   # Run in a Bash terminal from the repository root.
   (cd examples/navigator-cli && node dist/index.js --help)
   ```

   Success: the command list.

4. Run the tests:

   ```bash
   # Run in a Bash terminal from the repository root.
   (cd examples/navigator-cli && TMPDIR=/tmp npm test -- --testTimeout=30000)
   ```

   Success: a passing test summary. If tests fail only while creating a local test socket on Linux, the temporary path is too long. Set `TMPDIR` to a short private temporary path and rerun this step. Follow the CLI's interactive host setup before running an agent in non-interactive mode.
