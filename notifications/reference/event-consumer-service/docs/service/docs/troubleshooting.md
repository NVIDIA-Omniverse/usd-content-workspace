<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-troubleshooting)=
# Troubleshooting

Find the symptom, then check and fix as the table says.
For service logs, run `kubectl logs deployment/event-consumer-service -n storage-apis`.
For the policy Job, run `kubectl logs -n storage-apis -l app.kubernetes.io/component=queue-policy --tail=-1` within 15 minutes of the upgrade.

(ecs-troubleshooting-install-and-upgrade)=
## Install and upgrade

| Symptom | Check and fix |
|---|---|
| `helm install` or `helm upgrade` fails naming a value | Fix that value ({ref}`Configuration <ecs-configuration>`). |
| It fails naming `rabbitmq.managementApi` | `rabbitmq.managementApi.enabled must be true or false`: set it to `true` or `false`. Otherwise, with `rabbitmq.managementApi.enabled: true`, the read-only management credential is missing, or its Secret is the policy Job's. Create it ({ref}`Broker <ecs-broker-management-api>`). |
| It fails, or a pod exits at startup, naming an access-record operation | Use only the published `operation` names, with no blank entries, in only one of `operations.include` and `operations.exclude` ({ref}`Access records <ecs-access-logs-operations>`). |
| It fails naming `policyHook.managementApi` | Set `baseUrl` and `existingSecret.name`, or turn the Job off and apply the policies yourself ({ref}`Broker <ecs-broker>`). |
| The release fails, and the policy Job logs an ERROR beginning `Failed to apply` | `401`: wrong credential, or no `policymaker` tag or vhost access. `NewConnectionError` or a `5xx`: the cluster can't reach `policyHook.managementApi.baseUrl`. `vhost mismatch`: fix or empty `policyHook.managementApi.vhost`. Then upgrade again. |
| The Job pod never starts | Create the Secret named in `policyHook.managementApi.existingSecret.name`. |
| The Job is cut off with `DeadlineExceeded` | Set `policyHook.activeDeadlineSeconds` to at least 270. |
| A Job WARNING says a policy `also matches the dead-letter queue` | See {ref}`Dead-letter queue <ecs-dead-letter-queue>`. |

(ecs-troubleshooting-pods-not-ready)=
## Pods not ready

| Symptom | Check and fix |
|---|---|
| Pod stuck in `CreateContainerConfigError` | The Secret in `envSecretName`, or, with the management API on, in `rabbitmq.managementApi.existingSecret.name`, is missing or lacks a key. Create it ({ref}`Deployment <ecs-deployment>`). |
| Pod exits at startup naming a setting | Fix that value, for example a management URL with a bad port. |
| Pod never becomes ready, with no clients | It can't open its broker connection. Check the `rabbitmq_uri` in the Secret and the broker's health. |
| Pods go not ready under load | Expected above 720 streams; the autoscaler adds pods. At `channelPoolAutoscaling.maxReplicas`, raise it ({ref}`Capacity <ecs-capacity>`). |

(ecs-troubleshooting-capacity-refusals)=
## 503 or RESOURCE_EXHAUSTED

Find the service log line beginning `Capacity check:`:

| Log line | Meaning and fix |
|---|---|
| `memory-safe stream cap reached` | The pod is at its cap ({ref}`Capacity <ecs-capacity>`). Raise the broker's RAM and `rabbitmq.broker_stream_memory_budget_mib` together, or lower `rabbitmq.channel_prefetch_count`. Adding pods does not help. |
| `shedding re-routable stream at the shed threshold` | The pod holds 2,071 streams or more; the proxy retries elsewhere. If every pod is busy, raise `maxReplicas`. On a single pod, set `rabbitmq.max_re_routable_streams_per_pod` to the cap. |
| `refusing new non-durable stream (connector draining)` | The pod is stopping. Expected during rollouts; the proxy retries elsewhere. |
| `durable pool exhausted` | Raise `rabbitmq.durable_channel_pool_size`. |

(ecs-troubleshooting-consume-errors)=
## Consume errors

On REST these errors arrive inside the open stream, as an SSE `error` event. Client handling is in the {api-guide}`Notifications API guide <consuming-events.html>`.

| Symptom | Check and fix |
|---|---|
| `404` / `NOT_FOUND` consuming a durable queue | The queue was deleted, or had no consumer for `policyHook.policy.definition.expiresMs` (24 h) and was removed with its messages. The client recreates it with its saved id and filters. Raise `expiresMs` if clients stay away longer. |
| `404` / `NOT_FOUND` reconnecting a non-durable stream | The client returned after the 20 s grace (`rabbitmq.non_durable_queue_ttl_seconds`), or the queue's broker node was down. It starts a fresh stream. |
| `NOT_FOUND` on dead-letter management | The dead-letter queue is missing on the broker. Restart the pods to recreate it: `kubectl rollout restart deployment/event-consumer-service -n storage-apis`. |
| `500` / `INTERNAL` with `The broker cancelled this stream's consumer.` | The queue usually survives; the client reconnects. If it repeats on durable queues, clients may exceed the broker's acknowledgement timeout; check the broker log and `policyHook.policy.definition.consumerTimeoutMs` ({ref}`Broker <ecs-broker>`). |
| A durable queue keeps receiving events its client's filters dropped | With `rabbitmq.managementApi.enabled: false`, a filter update's `current_filter_groups` missed a filter the queue has. The client names that filter in its next update, or deletes and re-creates the queue. Or turn the management API on ({ref}`Broker <ecs-broker-management-api>`). |
| A browser app sees a network error instead of a status | Allow the app's origin: `httpProxy.corsPolicy.allowOrigin` behind the chart's ingress, `service.rest.corsAllowOrigins` for direct access. |
| Streams end during a rollout or settings change | Expected; clients reconnect. If idle SSE clients see resets, raise `shutdown.terminationGracePeriodSeconds` to about 70 ({ref}`Operations <ecs-operations>`). |

(ecs-troubleshooting-management-api)=
## Management API errors

With `rabbitmq.managementApi.enabled: true`, the service logs an ERROR beginning `Could not read the bindings of queue` with an HTTP status. Filter updates fail with `500` and change nothing.

| Status | Check and fix |
|---|---|
| `401` | Wrong user name or password, no `management` tag, or no permission entry on the vhost. |
| `403` | The user can't read the vhost's bindings. Check its permission entry. |
| `404` | The vhost does not exist, or, on newer RabbitMQ releases, the user has no permission entry on it. |

The permission entry belongs on the vhost in `rabbitmq_uri`. If the log instead shows WARNINGs that the management API `could not be reached` or `did not answer`, check that the pods can reach `rabbitmq.managementApi.baseUrl`.

(ecs-troubleshooting-dead-letter-queue-growing)=
## Dead-letter queue growing

Browse the dead-letter queue ({ref}`Dead-letter queue <ecs-dead-letter-queue>`) and group messages by `reason`:

| Reason | Meaning and fix |
|---|---|
| `REASON_DELIVERY_LIMIT` | Redelivered more than `policyHook.policy.definition.deliveryLimit` (10) times: clients nack without backoff, or their streams keep dropping. Fix the client before replaying. |
| `REASON_EXPIRED` | Messages waited in a durable queue longer than `messageTtlMs` (24 h). Consumers are absent or too slow. |
| `REASON_MAXLEN` | A durable queue reached `maxLength` (100,000), and its oldest messages moved here. Consumers are too slow. |

Dead letters expire after 14 days. A WARNING beginning `Dead-letter queue has no delivery limit of its own:` means the chart's dead-letter policy is missing; the service checks only with `rabbitmq.managementApi.enabled: true`.

(ecs-troubleshooting-events-not-delivered)=
## Events not delivered

| Log line | Meaning and fix |
|---|---|
| `Durable queue events dropped by authorization: ... reason=missing_storage_grant` | The consumer lacks the storage permission in `action`. Grant it, with no resource limit ({ref}`Authentication <ecs-authentication>`). |
| `... reason=configured_permission_denied` | The consumer lacks a configured event permission. Grant it, or narrow the queue's filters. |
| `... reason=unmapped_storage_type` or `reason=unclassified` | No grant fixes this. Report it with the log line. |
| `Durable queue consumer lacks a storage permission its filters need` | Grant the named `action`; refused events are removed for good. Logged only with `rabbitmq.managementApi.enabled: true`. |
| `storage listing did not authorize a directory` at INFO | Normal: the user can't list that folder, so gets none of its storage events. |
| The same line at WARNING | `permissions.storage_permissions.endpoints`, or the routing in front of the Storage API, doesn't match your storage deployment. |
| `Dropped a delivery whose body is not a UTF-8 JSON object` | Something published a non-event message. Publish only through the Event Aggregation Service. |
