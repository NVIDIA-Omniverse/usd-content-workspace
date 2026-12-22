<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Ingress Access

Expose the external Discovery catalog, Storage REST and gRPC, and User Info through authenticated TLS routes. Keep the internal Discovery catalog and backing databases private.

## Before You Begin

Start after [Discovery](discovery.md). Confirm that your cluster runs Contour and supports both resource types. Prepare the route values now and leave the running services private.

| Term | Meaning |
| --- | --- |
| Contour | The Envoy-based Kubernetes ingress controller whose resources the charts render. The operator's local tests pin Contour v1.33.5. |
| CRD | Kubernetes CustomResourceDefinition. Contour adds the two below. |
| HTTPProxy | Contour route resource (`projectcontour.io/v1`) that maps a TLS hostname and path to a Service. Each chart's `httpProxy` values render one. |
| ExtensionService | Contour resource that registers an external authorization service. Here it is `auth-extension`, the Envoy auth extension that validates tokens (the validator) from [Authentication](authentication.md). |

```bash
# Run in a Bash terminal.
kubectl get crd httpproxies.projectcontour.io extensionservices.projectcontour.io
kubectl -n storage-apis get services
```

Expect both CRDs and the Storage and Auto Discovery Services. Resolve missing resources before continuing.

Work from the repository root with `VALUES` from [Requirements](requirements.md). Provision DNS and TLS Secrets for the hostnames your overlays use. A wildcard certificate for `*.example.com` does not cover `grpc.storage.example.com` or `grpc.userinfo.example.com`; include the actual names in the certificate.

Keep access restricted to your test network while validating these routes. Cluster access controls must prevent external clients from reaching services directly and bypassing ingress authentication.

## Prepare Routes

Edit `$VALUES/discovery-auth.yaml`, `$VALUES/storage-auth.yaml`, and the ingress block in `$VALUES/userinfo.yaml`. Replace `example.com` with your domain and point DNS at the Contour load balancer. Reference existing TLS Secrets in `storage-apis`.

The overlays use these settings:

| Field | Type | Required Here | Allowed Value or Meaning |
| --- | --- | --- | --- |
| `httpProxy.enabled` | Boolean | Yes | `true` when exposing a service. |
| `httpProxy.fqdn.host`, `.domain` | Strings | Yes | Host prefix and domain; Storage and User Info also emit `grpc.` hosts. |
| `httpProxy.tls.enabled` | Boolean | Yes | `true`. |
| `httpProxy.tls.secretName` | String | Yes | Existing TLS Secret for the emitted hostnames. |
| `httpProxy.authExtension.enabled` | Boolean | Yes | `true` for every protected service. |
| `httpProxy.authExtension.extensionRef.name`, `.namespace` | Strings | Yes | Name and namespace of the actual Contour ExtensionService. |
| `openId.enabled` in Discovery | Boolean | Yes | `true` to publish client sign-in settings. |
| `openId.openIdConfigurationUri` in Discovery | String URL | Yes | Same tenant metadata URL as the validators. |
| `openId.clientRegistrations` in Discovery | Array of objects | Yes | Each entry has required string `name`, `clientId`, and `scope`. |
| `config.permissions.enabled` in Storage | Boolean | Yes | `true` to enforce resource policies. |
| `config.permissions.client.grpc.endpoint` in Storage | String URL | Yes | `http://permission-service:3010` in this namespace. |

Use the [current chart references](../../../skills/usd-content-workspace-expert/references/deploy-production-stack-ingress-and-tls.md) for other settings. The Discovery source chart routes its default proxy to external port 8081. Its auth-config routes intentionally bypass gateway authentication so a new client can discover how to sign in.

Check the rendered hostnames without installing anything:

```bash
# Run in a Bash terminal.
: "${VALUES:?Set VALUES as described in Requirements}"
helm template storage-service storage/reference/storage-service/helm \
  -n storage-apis -f "$VALUES/storage.yaml" -f "$VALUES/storage-auth.yaml" | grep 'fqdn:'
helm template auto-discovery-service discovery/reference/discovery-service/operator/helm/auto-discovery-service \
  -n storage-apis -f "$VALUES/discovery.yaml" -f "$VALUES/discovery-auth.yaml" | grep 'fqdn:'
helm template userinfo-service user-identity/reference/microsoft-graph-userinfo-service/helm/microsoft-graph-userinfo-service \
  -n storage-apis -f "$VALUES/userinfo.yaml" --set httpProxy.enabled=true | grep 'fqdn:'
```

Expect five hostnames on your domain: `grpc.storage`, `storage`, `discovery`, `grpc.userinfo` and `userinfo`. A Helm error such as `httpProxy.fqdn.domain is required when httpProxy.endpoints is empty` names the missing value.

Pause here. Continue to [Authentication](authentication.md), [User Info](userinfo.md) and [Permissions](permissions.md). Return to [Apply Protected Routes](#apply-protected-routes) once those services are ready.

## Apply Protected Routes

Confirm the `auth-extension` ExtensionService, User Info and Permission Service are ready. Check the TLS Secrets and the client settings from [Authentication](authentication.md). Apply the authentication overlays after their base configuration. Keep image overrides last.

```bash
# Run in a Bash terminal.
: "${VALUES:?Set VALUES as described in Requirements}"
helm upgrade --install storage-service storage/reference/storage-service/helm \
  -n storage-apis -f "$VALUES/storage.yaml" -f "$VALUES/storage-auth.yaml" \
  -f "$VALUES/images/storage.yaml" --wait
helm upgrade --install auto-discovery-service \
  discovery/reference/discovery-service/operator/helm/auto-discovery-service \
  -n storage-apis -f "$VALUES/discovery.yaml" -f "$VALUES/discovery-auth.yaml" \
  -f "$VALUES/images/discovery.yaml" --wait
helm upgrade --install userinfo-service \
  user-identity/reference/microsoft-graph-userinfo-service/helm/microsoft-graph-userinfo-service \
  -n storage-apis -f "$VALUES/userinfo.yaml" -f "$VALUES/images/userinfo.yaml" \
  --set httpProxy.enabled=true --wait
kubectl -n storage-apis get httpproxy
```

Expect valid HTTPProxy resources and TLS hosts that resolve from a client machine. Check the rendered Storage and User Info gRPC routes use HTTP/2 to their upstream service. A valid route does not prove the advertised endpoint is reachable or authorized.

## Check Sign-In Bootstrap and Enforcement

Set `DISCOVERY_URL` to the external HTTPS Discovery base URL, without the `/api/v2beta/services` catalog path. The operator also serves the catalog at the compatibility alias `/api/v2/services` with the identical response, for clients written before the v2beta path. Both paths sit behind the same protected route. From outside the cluster, request the sign-in settings without credentials:

```bash
# Run in a Bash terminal.
: "${DISCOVERY_URL:?Set the external Discovery HTTPS base URL}"
curl -fsS "${DISCOVERY_URL%/}/api/v1/auth-config"
curl -sS -o /dev/null -w '%{http_code}\n' "${DISCOVERY_URL%/}/api/v2beta/services"
```

Expect the configured provider/client registration from auth-config and HTTP `401` from the anonymous catalog request. If the catalog succeeds anonymously, stop the rollout to users and inspect its authorization binding.

| auth-config field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `openid_configuration` | URL string | Yes | OpenID provider metadata URL from `openId.openIdConfigurationUri`. |
| `clients` | Object | Yes | One entry per `openId.clientRegistrations` name. The chart adds `client_library` and `navigator` entries derived from `default` when they are not configured. |
| `clients.<name>.client_id` | String | Yes | The registration's `clientId`. |
| `clients.<name>.scope` | String | Yes | The registration's `scope`. |

## Prepare private client credentials

Before you begin, [Check Sign-In Bootstrap and Enforcement](#check-sign-in-bootstrap-and-enforcement) must return `401` for the anonymous catalog request. The writer, reader and ungranted identities must exist, with the grants from [Permissions](permissions.md).

Sign in through your configured client as the writer, reader and ungranted user in separate sessions. Obtain short-lived access tokens for the API audience. Each private curl file must contain a single line of the form `header = "Authorization: Bearer <access-token>"`. Use your credential manager or the following Bash helper in a private terminal. Paste only the token at each hidden prompt. Never send it to an agent or include it in a transcript.

```bash
# Run in a Bash terminal.
set +x
private_header() (
  umask 077
  local token file
  read -r -s -p "$1 access token: " token || exit 1
  printf '\n' >&2
  [[ $token =~ ^[A-Za-z0-9._~+/-]+=*$ ]] || exit 1
  file=$(mktemp "${VALUES:?}/$1.XXXXXXXX") || exit 1
  printf 'header = "Authorization: Bearer %s"\n' "$token" > "$file" || exit 1
  printf '%s\n' "$file"
)
unset AUTH_CONFIG READER_CONFIG DENIED_CONFIG
AUTH_CONFIG=$(private_header writer) &&
  READER_CONFIG=$(private_header reader) &&
  DENIED_CONFIG=$(private_header ungranted) &&
  export AUTH_CONFIG READER_CONFIG DENIED_CONFIG
```

Expect three private files in `$VALUES`. Stop if any prompt fails. Remove the files after the tests or when the tokens expire. Keep shell tracing disabled. Retrieve the authenticated catalog using the writer file:

```bash
# Run in a Bash terminal.
: "${AUTH_CONFIG:?Set the path of your private curl authentication configuration}"
curl -q --config "$AUTH_CONFIG" -fsS "${DISCOVERY_URL%/}/api/v2beta/services"
```

Expect `schema-version` 2 and client-reachable Storage and User Info endpoints. The [Discovery contract](../../../discovery/api/README.md) defines the complete response. Test an advertised endpoint from this same machine; a catalog entry alone does not prove routing works.

## Verify Two Identities

Before you begin, `AUTH_CONFIG`, `READER_CONFIG` and `DENIED_CONFIG` must name the private files from [Prepare private client credentials](#prepare-private-client-credentials), and the tokens must not have expired.

Run the [writer and reader test](integration-tests.md#compare-two-identities) against one disposable file. Use separate client sessions or private token configurations so credentials cannot carry over between users. Confirm that the denied reader write leaves the writer's stored bytes unchanged.

Run the [User Info membership checks](userinfo.md#verify-identity-and-membership). If you installed Notifications, [activate the consumer](notifications.md#activate-the-consumer) and verify delivery now. Otherwise continue to [Storage Navigator](navigator.md) or the [remaining services](../deploy.md#deploy-to-a-private-test-environment).

## Recover From a Failure

| Exact Error or Symptom | Action |
| --- | --- |
| `curl: (6) Could not resolve host` | Check DNS and the hostname in the matching overlay. |
| Certificate verification fails with `curl: (60)` | Check the client's trust chain and the certificate's hostnames. Do not bypass verification. |
| Auth-config returns `401`. | Confirm traffic reaches the Discovery chart's public auth-config route; inspect proxy configuration for a conflicting route. |
| The anonymous catalog request prints `200` instead of `401`. | Check `httpProxy.authExtension.enabled` and the referenced ExtensionService. Keep the deployment restricted. |
| Valid credentials return `401 Unauthorized`. | Follow [authentication recovery](authentication.md#recover-from-a-failure). |
| Storage returns `403 Forbidden` to an authorized user. | Follow [permission recovery](permissions.md#recover-from-a-failure); distinguish authentication from resource-policy decisions. |
| gRPC fails while REST works. | Check the `grpc.` DNS/TLS hostname, ingress HTTP/2 support, and advertised gRPC endpoint. |
| A `private_header` prompt prints no file path and the variables stay unset. | The pasted value was not a bare token, for example it included `Bearer `. Rerun the block and paste only the token. |

Use the [deployment validation reference](../../../skills/usd-content-workspace-expert/references/deploy-production-stack-validation.md) to finish checking redirects and external endpoints before granting broader access.
