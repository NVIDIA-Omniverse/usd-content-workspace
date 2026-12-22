<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(eas-authentication)=
# Authentication and permissions

Two settings control access, and they are independent:

- `principalSource` chooses how the service identifies the caller, and whether a bearer token is required.
- `permissions.enabled` turns on permission checks. While it is off, every caller who passes authentication may publish.

Permission checks need an identified caller, so they cannot be on while `principalSource` is `disabled`.
The chart refuses that combination, and any other invalid one, when it renders.

(eas-authentication-modes)=
## Authentication modes

| `principalSource` | Token required | How the caller is identified | Also set |
|---|---|---|---|
| `disabled` | No | Not identified. For test installs only. | `permissions.enabled: false` |
| `jwtUnverified` (default) | Yes | Reads the token's claims without checking the token. | A validator in front of the service (see the warning below) |
| `jwt` | Yes | Checks the token's signature and audience with your identity provider's public keys. | `openId.openIdConfigurationUri` and an audience |
| `opaque` | Yes | Asks your identity provider's userinfo endpoint. | `openId.openIdConfigurationUri` |
| `userInfoService` | Yes | Asks an external user-info service. | `userInfoService.uri` |

In every mode except `disabled`, a request without a usable token gets `401` (gRPC `UNAUTHENTICATED`) and nothing is published.
A token whose identity claim is missing or empty is refused the same way.
The health check, the OpenAPI pages, gRPC reflection and the Discovery listing need no token.

```{warning}
In `jwtUnverified` mode the service does not check the token's signature, audience or expiry.
Use it only behind a component that has already validated the token, such as the Envoy auth extension (`openId.enabled: true`).
If callers can reach the service without passing through that validator, use `jwt` or `opaque`.
```

(eas-authentication-jwt)=
## Verifying tokens in the service (`jwt`)

```yaml
principalSource: jwt
openId:
  openIdConfigurationUri: "https://login.microsoftonline.com/<tenant-id>/v2.0/.well-known/openid-configuration"
  clientRegistrations:
    - name: default
      clientId: "<client-id>"
  additionalJwtAudience:
    - "<another-accepted-audience>"
```

The accepted audiences (the token's `aud` claim) are the `clientId` of the registration named `default`, plus any in `additionalJwtAudience`.
`jwt` needs at least one.
If the service cannot reach the identity provider to fetch its keys, callers get `500` (gRPC `INTERNAL`), not `401`.

(eas-authentication-other-modes)=
## Other modes

```yaml
# Validate tokens with the identity provider's userinfo endpoint
principalSource: opaque
openId:
  openIdConfigurationUri: "https://login.microsoftonline.com/<tenant-id>/v2.0/.well-known/openid-configuration"
```

```yaml
# Resolve the caller with an external user-info service
principalSource: userInfoService
userInfoService:
  uri: "http://userinfo-service:8080"
```

In `userInfoService` mode the service calls `GET <uri>/api/v1alpha/users/me` with the caller's bearer token, and the response must contain a non-empty `id`.

In `jwt` mode the service caches the identity provider's signing keys for `authContextTtl` seconds (default 1800).

(eas-authentication-principal-claim)=
## Principal identity claim

`openId.principalIdClaim` (default `sub`) names the token or userinfo claim that identifies the caller.
On Azure AD, set it to `oid`, which is the same for a user across applications.

Set the same claim on the Event Consumer Service, and keep it stable.
Permission policies name callers by this claim's value, so changing it changes every caller's identity and existing policies stop matching.

(eas-authentication-permissions)=
## Permission checks

```yaml
principalSource: jwtUnverified   # any mode except disabled
permissions:
  enabled: true
  endpoint: "http://permission-service:3000"
  ttl_seconds: 600
```

Setting `permissions.endpoint` alone does not turn checks on; `permissions.enabled: true` does.
The service caches each decision for `ttl_seconds`.

With checks on, a caller may publish an event type only if a policy grants it `publish-event` on that type:

```text
permit(
  principal == Principal::"<principal-id>",
  action == Action::"event-aggregation-service:publish-event",
  resource == EventType::"omni.storage.created"
);
```

The principal ID is the value of the identity claim above.
A batch is refused with `403` (gRPC `PERMISSION_DENIED`) if any of its event types is not allowed, and then nothing in it is published.
Client-side details are in the {api-guide}`API guide <permissions.html#publishing-permissions>`.

This service has no `permissions.storage_permissions` setting; that is an Event Consumer Service setting.
