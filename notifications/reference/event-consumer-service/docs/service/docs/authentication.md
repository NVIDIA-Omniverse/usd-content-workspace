<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-authentication)=
# Authentication and permissions

Two kinds of setting control access, and they are independent:

- `principalSource` chooses how the service identifies the caller, and whether a bearer token is required.
- The permission gates decide what an identified caller may do. While they are off, every authenticated caller may use every queue and receive every event its filters match.

Permission checks need an identified caller, so they cannot be on while `principalSource` is `disabled`.
The chart refuses that combination, and any other invalid one, when it renders.

(ecs-authentication-modes)=
## Authentication modes

| `principalSource` | Token required | How the caller is identified | Also set |
|---|---|---|---|
| `disabled` | No | Not identified. For test installs only. | `permissions.enabled: false` |
| `jwtUnverified` (default) | Yes | Reads the token's claims without checking the token. | A validator in front of the service (see the warning below) |
| `jwt` | Yes | Checks the token's signature and audience with your identity provider's public keys. | `openId.openIdConfigurationUri` and an audience |
| `opaque` | Yes | Asks your identity provider's userinfo endpoint. | `openId.openIdConfigurationUri` |
| `userInfoService` | Yes | Asks an external user-info service. | `userInfoService.uri` |

In every mode except `disabled`, a request without a usable token gets `401` (gRPC `UNAUTHENTICATED`).
A token whose identity claim is missing or empty is refused the same way.

```{warning}
In `jwtUnverified` mode the service does not check the token's signature, audience or expiry.
Use it only behind a component that has already validated the token, such as the Envoy auth extension (`openId.enabled: true`).
If callers can reach the service without passing through that validator, use `jwt` or `opaque`.
```

(ecs-authentication-jwt)=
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

(ecs-authentication-other-modes)=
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

(ecs-authentication-streams)=
## Open streams

The token is checked once, when a request starts.
Each event on an open stream is still authorized, and a stream whose access lapses ends with `401` or `403`; the client then reconnects ({api-guide}`API guide <consuming-events.html>`).

(ecs-authentication-no-token)=
## Endpoints served without a token

- REST: the health checks `/api/v1/health` and `/api/v1beta/health`; the capacity data the autoscaler reads, `/api/v1/metrics/channel-pool` and `/api/v1beta/metrics/channel-pool`; and the API pages `/docs`, `/docs/oauth2-redirect`, `/openapi.json` and `/redoc`.
- gRPC: the health service, server reflection and the Discovery listing.

(ecs-authentication-principal-claim)=
## Principal identity claim

`openId.principalIdClaim` (default `sub`) names the token or userinfo claim that identifies the caller; a caller without a value for it is refused.
On Azure AD, use `oid`, which is the same for a user across applications.
The value appears in logs, so never use a claim holding a name or email address.

Set the same claim on the Event Aggregation Service, and keep it stable.
Permission policies name callers by this claim's value, so changing it changes every caller's identity and existing policies stop matching.
Durable queues do not depend on it, so a change keeps existing queues and their messages.

(ecs-authentication-gates)=
## Permission gates

| Setting (default `false`) | Protects | Needs |
|---|---|---|
| `permissions.enabled` | Durable-queue create, update, consume and delete; dead-letter management; storage events on durable queues; event types listed in `permissions.content` | `permissions.endpoint` (the permission service), and the policies below |
| `permissions.storage_permissions.enabled` | Storage events on non-durable streams: a stream receives a folder's events only if its caller may list that folder in the Storage API | `permissions.storage_permissions.endpoints` (the Storage API) |
| `permissions.per_queue.enabled` | Each durable queue separately, instead of all durable queues together | `permissions.enabled: true`, and the resource types below |

All three need a `principalSource` other than `disabled`.
Turn on both of the first two to control every storage event; each covers only its own queue type.

```yaml
principalSource: jwtUnverified   # any mode except disabled
permissions:
  enabled: true
  endpoint: "http://permission-service:3000"
  ttl_seconds: 600
  storage_permissions:
    enabled: true
    endpoints:
      - "http://storage-service:8012"
```

A new grant or revocation takes up to `permissions.ttl_seconds` to apply.
A refused storage folder is checked again at most every 30 seconds (`permissions.storage_permissions.unauthorized_recheck_seconds`).

With `permissions.enabled`, an event on a durable queue that the consumer may not receive is removed from the queue and never delivered.
Grant event permissions before a consumer starts.

(ecs-authentication-register)=
## Registering the service in the permission service

Register the service `event-consumer-service` in your permission service with these actions:

| Action | Allows |
|---|---|
| `create-durable-queues` | Creating a durable queue, attaching to an existing one, and replacing its filters |
| `consume-durable-queues` | Reading from a durable queue |
| `delete-durable-queues` | Deleting a durable queue |
| `inspect-and-replay-all-dlq` | Browsing, replaying and discarding dead-lettered messages ({ref}`Dead-letter queue <ecs-dead-letter-queue>`) |
| `consume-all-storage-create-events` | Receiving `omni.storage.created` and `omni.storage.dir_created` on durable queues |
| `consume-all-storage-delete-events` | Receiving `omni.storage.deleted` and `omni.storage.dir_deleted` on durable queues |

Policies name the action with the service prefix:

```text
permit(
  principal == Principal::"<principal-id>",
  action == Action::"event-consumer-service:inspect-and-replay-all-dlq",
  resource
);
```

By default the durable-queue actions cover every durable queue, so grant them to the service accounts that run queues, not to broad user groups.

To protect other event types, list each one with its own action in `permissions.content`.
Both durable and non-durable streams check them, on the resource type `EventResourceId`, whose ID is the event's `resource_id`:

```yaml
permissions:
  content: |-
    event_permissions:
      - event_type: thumbnail.created
        action: read-thumbnails
```

Grant it as `event-consumer-service:read-thumbnails`.
Event types not listed are delivered to every caller whose filters match.
The {api-guide}`API guide <permissions.html>` has more policy examples.

(ecs-authentication-per-queue)=
## Per-queue authorization

Per-queue authorization makes each durable-queue check name its queue as the resource `DurableQueue::"<queue-id>"`, so you can grant each queue separately.

1. Register `DurableQueue` and `EventResourceId` as resource types of `event-consumer-service` in the permission service, and keep them registered together. If you register only one, existing grants can stop matching.
2. Set `permissions.per_queue.enabled: true`. Existing grants leave the resource open, so they still match every queue and nothing changes yet.
3. Add per-queue grants for every queue each caller uses, consume grants first. A durable queue left without a reader for 24 hours is deleted with its messages.
4. Narrow or remove the broad grants of the three durable-queue actions only.

Dead-letter management and event permissions work the same in both modes.
Turning per-queue authorization off again makes per-queue grants and per-queue `forbid` policies stop applying.
