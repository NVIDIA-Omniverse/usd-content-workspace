<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(eas-troubleshooting)=
# Troubleshooting

Find the symptom, then check and fix as the table says.
For logs, run `kubectl logs deployment/event-aggregation-service -n storage-apis`.

(eas-troubleshooting-install)=
## Install and upgrade

| Symptom | Check and fix |
|---|---|
| `helm install` or `helm upgrade` fails with a message naming a value | The chart refused that value or combination. Fix the named value; {ref}`Configuration <eas-configuration>` lists the allowed ones. |
| It fails asking for an `endpoint.grpc` | Tracing or metrics is on without a collector address. Set `observability.tracing.endpoint.grpc` or `observability.metrics.endpoint.grpc`. |
| It fails on `terminationGracePeriodSeconds` | Keep it at least `settleDelaySeconds + drainWindowSeconds + 10` ({ref}`Operations <eas-operations-shutdown>`). |
| It fails on `healthCheckingEnabled` | Replace both gRPC probes in the same change ({ref}`Replacing the gRPC probes <eas-operations-probes>`). |
| It fails, or a pod exits at startup, naming an access-record operation | Use only `publish_event` and `batch_publish_events`, with no blank entries, in only one of `operations.include` and `operations.exclude` ({ref}`Access records <eas-access-logs-operations>`). |

(eas-troubleshooting-startup)=
## Startup and readiness

| Symptom | Check and fix |
|---|---|
| Pod in `CrashLoopBackOff`, logs show a connection error after `Connecting to rabbitmq...` | The broker is unreachable or refuses the login. Check the `rabbitmq_uri` in the Secret: host, port, user, password and vhost. Check that the broker is running. |
| Pod stuck in `CreateContainerConfigError` | The Secret named in `envSecretName` is missing, or has no `rabbitmq_uri` key. Create it ({ref}`Deployment <eas-deployment-secrets>`). |
| Pod exits at startup with a settings error | A value the chart cannot check is invalid, for example a malformed `rest.corsAllowOrigins` entry or forwarded header name. The log names it. |
| Pod in `ImagePullBackOff` | Check `image.pullSecrets` and that the Secret holds a valid NGC key. |

(eas-troubleshooting-auth)=
## Authentication and permissions

| Symptom | Check and fix |
|---|---|
| Every request gets `401` / `UNAUTHENTICATED` | Callers send no token, or `principalSource` expects a different kind. For a tokenless test install, set `principalSource: disabled`. |
| `401` after an upgrade, for callers that worked before | Their tokens lack the claim in `openId.principalIdClaim`, or it is empty. Check a token's claims. |
| `401` in `jwt` mode | The token's audience is not accepted. Add it to the `default` client registration or `openId.additionalJwtAudience`. |
| `500` / `INTERNAL` in `jwt` mode | The service cannot reach your identity provider to fetch its keys. Check `openId.openIdConfigurationUri` and the network path. |
| `403` / `PERMISSION_DENIED` | No policy lets this caller publish this event type. Grant `publish-event` on the `EventType` ({ref}`Permission checks <eas-authentication-permissions>`). Check the policy's principal is the value of the identity claim. |
| Permission checks don't seem to run | Set `permissions.enabled: true`; the endpoint alone does nothing. |

(eas-troubleshooting-publishing)=
## Publishing

| Symptom | Check and fix |
|---|---|
| Clients get `200` but report failed results (`success: false`), and the logs show `Failed to publish an event` | The broker refused or dropped the publish. Check the broker's health and alarms (memory, disk). Clients should retry the failed events ({api-guide}`API guide <publishing-events.html#error-handling>`). |
| Failed results that say `Service is shutting down` | The pod was stopping. Clients should retry; another pod takes the retry. |
| Failed results during load spikes, with `rabbitmq.channel_overflow_enabled: false` | The channel pool is full. Raise `rabbitmq.channel_pool_size`, add pods, or turn overflow back on ({ref}`Scaling <eas-scaling-channels>`). |
| `413` on REST, or `RESOURCE_EXHAUSTED` on gRPC | The request is over 4 MiB. Publishers should split it. Raise `rest.maxRequestBytes` only with the broker's limit ({ref}`Broker <eas-broker-message-size>`). |
| Large events fail at the broker | The published message is over the broker's `max_message_size`. Lower `rest.maxRequestBytes` or raise the broker's limit. |
| A browser app sees a network error instead of a status | Allow the app's origin: `httpProxy.corsPolicy.allowOrigin` behind the chart's ingress, `rest.corsAllowOrigins` for direct access. Without the ingress, a `413` carries no CORS headers, so a browser sees an oversized request as a network error. |
| `422` or `INVALID_ARGUMENT` | The request breaks an event rule, such as an event type with `/`. The response names the field ({api-guide}`API guide <publishing-events.html#event-type>`). |

(eas-troubleshooting-delivery)=
## Events published but not delivered

| Symptom | Check and fix |
|---|---|
| Publishes succeed but consumers receive nothing | Both services must use the same broker and vhost. Compare the `rabbitmq_uri` values. |
| Consumers receive events only some of the time | Check the consumer side with the Event Consumer Service's {ecs-guide}`Troubleshooting <troubleshooting.html>` page. |
| Events lost after a broker restart | Events are non-persistent; only quorum queues keep them ({ref}`Broker <eas-broker-persistence>`). |
