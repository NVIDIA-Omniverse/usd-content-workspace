<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-configuration)=
# Configuration

You configure the service through its Helm values.
Most service settings set an `OMNI_EVENTS_*` environment variable, which `helm show values` names.
Where the container's own default differs from the chart's, the table gives both.

The chart checks most values when it renders, so a bad value fails `helm install` or `helm upgrade` with a message that names it.
A `helm upgrade` that changes a setting the pods read, or the contents of the broker or management Secret, restarts the service pods ({ref}`Operations <ecs-operations>`).

(ecs-configuration-required)=
## Required

| Helm value | Default | What it does |
|---|---|---|
| `envSecretName` | `event-consumer-env` | The Secret holding the broker address under the key `rabbitmq_uri`, plus `redis_uri` when Redis is on ({ref}`Deployment <ecs-deployment>`). |
| `image.pullSecrets` | `[]` | Image pull Secrets for `nvcr.io`. |
| `policyHook.managementApi.baseUrl` | `""` | The management API URL, such as `http://rabbitmq.<namespace>.svc.cluster.local:15672`. The service pods use it too when `rabbitmq.managementApi.enabled` is `true`. |
| `policyHook.managementApi.existingSecret.name` | `""` | The Secret holding a `policymaker` broker user for the policy Job only. Must differ from the service's management Secret. |
| `principalSource` | `jwtUnverified` | How callers are authenticated: `disabled`, `jwtUnverified`, `jwt`, `opaque` or `userInfoService` ({ref}`Authentication <ecs-authentication>`). |

With `policyHook.enabled: false`, the two `policyHook.managementApi` values are not needed.

(ecs-configuration-common)=
## Commonly tuned

(ecs-configuration-common-management-api)=
### Service access to the management API

Off by default. See {ref}`Broker <ecs-broker-management-api>` before turning it on.

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `rabbitmq.managementApi.enabled` | `false` | Lets the service pods read the RabbitMQ management API: a durable-queue filter update then replaces the whole filter set, and the service warns about durable consumers missing a storage permission and dead-letter queues with no delivery limit. |
| `rabbitmq.managementApi.existingSecret.name` | `""` | With `enabled: true`, the Secret holding the service's read-only management user, under the keys `username` and `password`. Ignored otherwise. |

With `enabled: true` and `policyHook.enabled: false`, also set `rabbitmq.managementApi.baseUrl`.
Without the chart, turn it on with `OMNI_EVENTS_RABBITMQ_MANAGEMENT_ENABLED=true`, and also set `OMNI_EVENTS_RABBITMQ_MANAGEMENT_URL`, `OMNI_EVENTS_RABBITMQ_MANAGEMENT_USERNAME` and `OMNI_EVENTS_RABBITMQ_MANAGEMENT_PASSWORD`, or the service does not start.

(ecs-configuration-common-authentication)=
### Authentication and permissions

See {ref}`Authentication <ecs-authentication>`.

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `openId.openIdConfigurationUri` | `""` | Your identity provider's OpenID discovery URL. Needed by `jwt` and `opaque`. |
| `openId.clientRegistrations` | `[]` | The `clientId` of the entry named `default` is an accepted token audience in `jwt` mode. |
| `openId.additionalJwtAudience` | `[]` | More accepted token audiences in `jwt` mode. |
| `openId.principalIdClaim` | `sub` | The token claim that identifies the caller, such as `oid` for Microsoft Entra ID. Never use a name or email claim: it appears in logs. |
| `openId.enabled` | `false` | Puts the Envoy auth extension in front of the ingress routes. Does not change how the service authenticates. |
| `userInfoService.uri` | `http://userinfo-service:8080` | The user-info service, used only by `userInfoService` mode. |
| `permissions.enabled` | `false` | Turns on permission checks for durable queues, dead-letter management and the event types in `permissions.content`. Needs authentication on. |
| `permissions.endpoint` | `http://permission-service:3000` | The permission service. |
| `permissions.ttl_seconds` | `600` | How long a permission decision is cached, in seconds. |
| `permissions.per_queue.enabled` | `false` | Names each durable queue in its permission checks, so you can grant queues one by one. |
| `permissions.content` | `event_permissions: []` | Per-event-type permission rules, as YAML. |
| `permissions.storage_permissions.enabled` | `false` | Checks storage events on non-durable streams with the Storage API. Independent of `permissions.enabled`. |
| `permissions.storage_permissions.endpoints` | `["http://storage-service:8012"]` | The Storage API used for those checks. |

(ecs-configuration-common-capacity)=
### Capacity and autoscaling

Read {ref}`Capacity <ecs-capacity>` before changing these.

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `resources` | requests `250m` / `256Mi`, limits `500m` / `512Mi` | CPU and memory per service pod. |
| `rabbitmq.broker_stream_memory_budget_mib` | `1024` | Broker memory, in MiB, for all pods' non-durable streams; each pod's stream cap is its share. Raise it, with broker RAM, when the cap refuses streams. |
| `rabbitmq.channel_prefetch_count` | `15` | Messages the broker sends ahead to each non-durable stream. Lower fits more streams in the budget. `0` (unlimited) needs `rabbitmq.max_non_durable_streams_per_pod`. |
| `rabbitmq.channel_client_limit` | `8` | Non-durable streams per broker channel. With `rabbitmq.channel_pool_size`, it sets each pod's target of 800 streams, which drives readiness and autoscaling. |
| `channelPoolAutoscaling.enabled` | `true` | Runs the chart's autoscaler, which scales on free stream capacity. Needs `service.rest.enabled`. |
| `channelPoolAutoscaling.minReplicas` | `3` | Fewest pods, at least `1`. Lower values can make the fleet flap. To stop the service, scale the Deployment to 0 by hand, and back to this value to restart it. |
| `channelPoolAutoscaling.maxReplicas` | `10` | Most pods. Each pod's stream cap is the broker budget divided by this, so raise the budget with it. |
| `channelPoolAutoscaling.minAvailableCapacity` | `800` | Spare streams the autoscaler keeps, about one pod. It adds a pod below this and removes one only after lasting spare capacity well above it. |
| `replicaCount` | `1` | The pod count while autoscaling is off; the broker budget is then shared across this many pods. |

(ecs-configuration-common-broker-policies)=
### Broker policies and dead letters

The policy Job applies the `policyHook` values to durable queues on every install and upgrade ({ref}`Broker <ecs-broker>`).
Set the two `rabbitmq.dead_letter_queue_*` values before the first install: later, they only log a `Dead-letter queue argument mismatch` error ({ref}`Dead-letter queue <ecs-dead-letter-queue>`).

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `policyHook.enabled` | `true` | Runs the policy Job. Turn it off only if you apply equivalent policies yourself. |
| `policyHook.policy.definition.deliveryLimit` | `10` | Redeliveries a message gets before it is dead-lettered. |
| `policyHook.policy.definition.messageTtlMs` | `86400000` (24 h) | Age at which a message is dead-lettered. |
| `policyHook.policy.definition.maxLength` | `100000` | Messages per durable queue. When full, the oldest is dead-lettered. |
| `policyHook.policy.definition.expiresMs` | `86400000` (24 h) | Deletes a durable queue and its messages after this long with no consumer; clients must recreate it. `null` never deletes. |
| `rabbitmq.dead_letter_queue_message_ttl_ms` | `1209600000` (14 days) | How long a dead letter is kept. |
| `rabbitmq.dead_letter_queue_max_length` | `1000000` | The most dead letters kept; the oldest go first. |

(ecs-configuration-common-shutdown)=
### Shutdown

See {ref}`Operations <ecs-operations>`.

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `shutdown.settleDelaySeconds` | `15` (container: `0`) | How long a stopping pod keeps serving, so in-cluster traffic moves off it first. |
| `shutdown.drainWindowSeconds` | `30` | Longest wait for open non-durable streams to end before the pod closes the rest. |
| `shutdown.terminationGracePeriodSeconds` | `60` | Kubernetes' limit on pod shutdown. At least settle + drain + 10; the chart checks. Use about `70` if clients hold idle SSE streams. |

(ecs-configuration-common-observability)=
### Observability

See {ref}`Monitoring <ecs-monitoring>`.

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `observability.logging.level` | `""` (`INFO`) | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`, for the service and the autoscaler. |
| `observability.logging.structured.enabled` | `false` | Writes each log line as one JSON object. |
| `observability.logging.access.enabled` | `false` | Writes JSON access records ({ref}`Access logs <ecs-access-logs>`). |
| `observability.logging.access.operations.include` | `[]` | Only these operations write access records. Set at most one of the two lists ({ref}`Choosing operations <ecs-access-logs-operations>`). |
| `observability.logging.access.operations.exclude` | `[]` | These operations write no access records. |
| `observability.tracing.enabled`, `.endpoint.grpc` | `false`, `""` | Exports traces over OTLP/gRPC to this collector, such as `http://otel-collector.<namespace>.svc:4317`. |
| `observability.metrics.enabled`, `.endpoint.grpc` | `false`, `""` | Exports metrics over OTLP/gRPC to this collector. |

(ecs-configuration-common-ingress)=
### Ingress, REST, Redis and tests

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `httpProxy.enabled` | `false` | Creates Contour `HTTPProxy` routes for REST and gRPC ({ref}`Deployment <ecs-deployment>`). |
| `httpProxy.fqdn.host`, `.domain` | `event-consumer`, `nodomain.none` | The public host name is `<host>.<domain>`. |
| `httpProxy.tls.enabled`, `.secretName` | `false`, `""` | Serves the routes over TLS with the certificate in this Secret. |
| `httpProxy.tls.certManager.enabled` | `false` | Requests that certificate from cert-manager, using `httpProxy.tls.certManager.issuerRef`. |
| `httpProxy.corsPolicy.*` | any origin, no credentials | CORS answered at the ingress. |
| `service.annotations` | `{}` | Annotations on the Kubernetes Service, for example the Discovery opt-in. |
| `service.rest.enabled` | `true` (container: `false`) | Serves the REST API, including SSE streams. The autoscaler needs it. |
| `service.rest.corsAllowOrigins` | `[]` | Browser origins the service itself allows, such as `https://app.example.com`. Empty allows none; `*` and `null` are refused. |
| `redis.enabled` | `false` | Caches storage permissions in Redis or Valkey, which speeds up reconnects. Needs `redis_uri` in the `envSecretName` Secret. |
| `tests.enabled`, `tests.auth` | `false`, `{}` | The chart's `helm test` smoke tests and their token ({ref}`Deployment <ecs-deployment>`). |

(ecs-configuration-advanced)=
## Advanced tuning

Leave these at their defaults unless a page of this guide says otherwise.

(ecs-configuration-advanced-broker-connection)=
### Broker connection and management API

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `rabbitmq.channel_pool_size`, `.channel_pool_min_size` | `100`, `75` | Channels per pod for non-durable streams, at most and at startup. |
| `rabbitmq.channel_overflow_enabled` | `true` | Lets a pod take streams past its target, up to its cap. With `false`, it refuses them at the target. |
| `rabbitmq.channel_wait_ms`, `.durable_channel_wait_ms` | `500`, `500` | How long a new stream or durable operation waits for a free channel, in milliseconds. |
| `rabbitmq.durable_channel_pool_size`, `.durable_channel_pool_min_size` | `100`, `0` | Channels per pod for durable queues and dead-letter management, at most and at startup. |
| `rabbitmq.non_durable_queue_ttl_seconds` | `20` | How long a dropped non-durable stream's queue keeps collecting events, so the client can resume without a gap. Longer uses more broker memory. |
| `rabbitmq.server_ack_delay_seconds` | `2.0` | How long a sent message stays unacknowledged, so the broker redelivers it if the connection drops. Longer means more duplicates and a lower top rate per stream. |
| `rabbitmq.consumer_liveness_poll_seconds` | `15.0` | How soon an idle stream notices that the broker dropped its consumer. Lower it for faster failover; it costs no broker traffic. |
| `rabbitmq.durable_consumer_prefetch_count` | `20` | Messages in flight per durable consumer. Lower values requeue fewer messages on a disconnect. |
| `rabbitmq.dead_letter_browse_prefetch_count` | `10` | Dead letters one management session holds; other sessions cannot see them meanwhile. |
| `rabbitmq.managementApi.baseUrl` | `""` (the policy Job's URL) | With `rabbitmq.managementApi.enabled: true`, set it when the service pods reach the management API at another address. |
| `policyHook.managementApi.vhost` | `""` (the vhost in `rabbitmq_uri`) | Pins the vhost the policies go to; it must match `rabbitmq_uri`. Write `/prod`, not `%2Fprod`. |
| `*.managementApi.existingSecret.usernameKey`, `.passwordKey` | `username`, `password` | Key names in the two management Secrets. |

(ecs-configuration-advanced-capacity)=
### Capacity and autoscaling

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `rabbitmq.max_non_durable_streams_per_pod` | `null` (computed) | A fixed per-pod stream cap that replaces the computed one. Set it only from your own measurements. |
| `rabbitmq.max_re_routable_streams_per_pod` | `null` (halfway from target to cap) | Streams per pod above which REST/SSE and proxied gRPC streams are refused, keeping room for direct gRPC clients. With one pod, set it at or above the cap. |
| `rabbitmq.readiness_min_available_channels` | `80` | Stream slots (not channels) held back below the target. With fewer free, the pod reports not ready, which steers traffic and scale-out; it keeps serving. |
| `channelPoolAutoscaling.scaleUpCooldownSeconds`, `.scaleDownCooldownSeconds` | `10`, `1800` | Minimum wait between scale-ups, and between scale-downs. |
| `channelPoolAutoscaling.scaleDownWindowSeconds` | `300` | Scale-down uses the least spare capacity over this window, so a brief lull does not remove pods. |
| `channelPoolAutoscaling.postScaleUpStabilizationSeconds` | `600` | No scale-down for this long after a scale-up. Keep it at or above `scaleDownWindowSeconds`. |
| `channelPoolAutoscaling.pollIntervalHotSeconds`, `.pollIntervalColdSeconds` | `2.0`, `15.0` | How often the autoscaler checks, when busy and when idle. |
| `channelPoolAutoscaling.metricsTimeoutSeconds` | `5.0` | Longest wait for a pod's capacity report; a late pod is skipped that round. |

(ecs-configuration-advanced-policy-job)=
### Policy Job

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `policyHook.policy.definition.overflow` | `drop-head` | What a full durable queue does. `reject-publish` can fail other consumers' publishes. |
| `policyHook.policy.definition.consumerTimeoutMs` | `null` (broker default, 30 min) | How long a durable consumer may leave a message unacknowledged before the broker cancels it. Minimum `60000`; start at `300000` or more. |
| `policyHook.policy.priority` | `0` | Raise it only to win over another broker policy matching the same queues. |
| `policyHook.deadLetterPolicy.enabled` | `true` | Applies the dead-letter-queue policy, which keeps returned dead letters from being deleted. |
| `policyHook.deadLetterPolicy.definition.messageTtlMs`, `.maxLength` | `null`, `null` | Lower the dead-letter queue's retention or length on an existing queue. |
| `policyHook.backoffLimit`, `.activeDeadlineSeconds` | `1`, `270` | Job retries and overall time limit, in seconds. Keep the limit below Helm's `--timeout`. |
| `policyHook.ttlSecondsAfterFinished` | `900` | Seconds before a finished Job is deleted. `0` keeps it. |

(ecs-configuration-advanced-network)=
### Ports, gRPC and proxy

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `service.grpc.port`, `service.rest.port`, `service.type` | `50051` (container: `50052`), `8000`, `ClusterIP` | The ports and Service type. Change the probes' port with the gRPC port. |
| `service.grpc.keepaliveTimeMs`, `.keepaliveTimeoutMs` | `30000`, `10000` | Ping interval and answer timeout on idle gRPC connections. Lower frees a vanished client's capacity sooner. |
| `service.grpc.healthCheckingEnabled` | `true` | Serves the health checks the probes use. To turn it off, replace both probes ({ref}`Monitoring <ecs-monitoring-health>`). |
| `service.grpc.reflectionEnabled`, `.capabilitiesEnabled` | `true`, `true` | Serve gRPC reflection and the Discovery listing. Discovery needs the second. |
| `httpProxy.timeoutPolicy.response`, `.idle` | `10s`, `10s` | Timeouts for ordinary requests. Streams have fixed, longer ones. |
| `httpProxy.streaming.retryPolicy.enabled`, `.count` | `true`, `2` | Retries a stream open on another pod when a pod is full or stopping. Turn off with `enabled: false`, not `count: 0`. |
| `httpProxy.unary.retryPolicy.enabled`, `.count` | `true`, `3` | Retries ordinary requests that never reached a pod, such as during a rollout. |
| `httpProxy.streaming.loadBalancerPolicy.strategy` | `RoundRobin` | How Envoy spreads new streams. `WeightedLeastRequest` balances better when nearly all clients use the ingress. |
| `httpProxy.authExtension.*` | off, `auth-extension`, `2s` | The Envoy auth extension's reference and timeout. |
| `httpProxy.grpc`, `httpProxy.rest` | `{}` | Per-route overrides of any `httpProxy` setting. |

(ecs-configuration-advanced-other)=
### Other services and telemetry

The other telemetry settings are on {ref}`Monitoring <ecs-monitoring>` and {ref}`Access records <ecs-access-logs>`, and the identity and permission cache times on {ref}`Authentication <ecs-authentication>`.

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `redis.cache_writer_buffer_cap` | `10000` | Pending Redis writes buffered per stream. Raise it if the `cache_writer.drops` metric climbs. |

(ecs-configuration-advanced-pods)=
### Pods

| Helm value | Default | What it does / adjust when |
|---|---|---|
| `image.repository`, `.tag`, `.pullPolicy` | `nvcr.io/nvidia/omniverse/event-consumer-service`, the chart's release, `IfNotPresent` | The service image. |
| `livenessProbe`, `readinessProbe` | gRPC on `50051` | The health probes. A replacement readiness probe loses the capacity and shutdown signals. |
| `channelPoolAutoscaling.resources`, `policyHook.resources` | `10m` / `64Mi` requests | CPU and memory of the autoscaler and the policy Job. |
| `secrets.csi.*` | off | Mounts secrets with the Secrets Store CSI Driver. |
| `volumes`, `volumeMounts`, `nodeSelector`, `tolerations`, `affinity`, `podAnnotations`, `podLabels` | empty | Standard pod settings. |

(ecs-configuration-leave-unchanged)=
## Leave unchanged

Don't change these: they have no effect, exist for compatibility, or must match fixed names in the service or the Event Aggregation Service.
The `OMNI_EVENTS_*` settings have no Helm value.

- `rabbitmq.durable_channel_prefetch_count` (no effect) and `rabbitmq.durable_channel_client_limit`
- `shutdown.drainPollIntervalSeconds`
- `openId.tokenVerificationType` (not used)
- `permissions.yaml_file_path`
- `policyHook.policy.name`, `policyHook.deadLetterPolicy.name`, `policyHook.deadLetterPolicy.priority` and `policyHook.deadLetterPolicy.definition.deliveryLimit`
- `podSecurityContext`, `securityContext`, `serviceAccount.*`, `nameOverride`, `fullnameOverride` and `service.nameOverride`
- `OMNI_EVENTS_DEAD_LETTER_EXCHANGE_NAME`, `OMNI_EVENTS_DEAD_LETTER_QUEUE_NAME` and `OMNI_EVENTS_DEAD_LETTER_ROUTING_KEY`
- `OMNI_EVENTS_ROUTING_HASH_LENGTH`, `OMNI_EVENTS_ROUTING_EVENT_TYPE_HASH_LENGTH`, `OMNI_EVENTS_ROUTING_MAX_PREFIX_DEPTH` and `OMNI_EVENTS_ROUTING_MAX_EVENT_TYPE_PARTS`
- `OMNI_EVENTS_SCALER_METRICS_PATH` and `OMNI_EVENTS_GRPC_KEEPALIVE_PERMIT_WITHOUT_CALLS`

The `telemetry` block and a top-level `logging.level` are deprecated; use the `observability` values ({ref}`Monitoring <ecs-monitoring>`).
