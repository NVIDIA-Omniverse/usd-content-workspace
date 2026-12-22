<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(eas-configuration)=
# Configuration

You configure the service through its Helm values.
The chart turns each value into an environment variable; the variable names are listed for anyone running the container without the chart.
The default shown is the chart's.
Where the container's own default differs, the table gives both.

The chart checks most values when it renders, so a bad value fails `helm install` or `helm upgrade` with a message that names it.
Changing a setting the pods read and upgrading replaces the pods in a rolling update ({ref}`Operations <eas-operations-config-changes>`).

(eas-configuration-required)=
## Required

| Helm value | Default | What it does | Env var |
|---|---|---|---|
| `envSecretName` | `event-aggregation-env` | The Secret holding the broker address under the key `rabbitmq_uri` ({ref}`Deployment <eas-deployment-secrets>`). | `OMNI_EVENTS_RABBITMQ_URI` (container default `amqp://127.0.0.1:5672`) |
| `image.pullSecrets` | `[]` | Image pull Secrets for `nvcr.io`. | |
| `principalSource` | `jwtUnverified` | How callers are authenticated: `disabled`, `jwtUnverified`, `jwt`, `opaque` or `userInfoService` ({ref}`Authentication <eas-authentication>`). | `OMNI_EVENTS_PRINCIPAL_SOURCE` |

(eas-configuration-common)=
## Commonly tuned

**Authentication and permissions** ({ref}`Authentication <eas-authentication>`)

| Helm value | Default | What it does | Env var |
|---|---|---|---|
| `openId.openIdConfigurationUri` | `""` | Your identity provider's OpenID discovery URL. Needed by `jwt` and `opaque`. | `OMNI_EVENTS_OPENID_CONFIGURATION_URI` |
| `openId.clientRegistrations` | `[]` | The `clientId` of the entry named `default` is an accepted token audience in `jwt` mode. | `OMNI_EVENTS_JWT_AUDIENCES` |
| `openId.additionalJwtAudience` | `[]` | More accepted token audiences in `jwt` mode. | `OMNI_EVENTS_JWT_AUDIENCES` |
| `openId.principalIdClaim` | `sub` | The claim that identifies the caller. Must match the Event Consumer Service; keep it stable, since permission policies name callers by it. | `OMNI_EVENTS_PRINCIPAL_ID_CLAIM` |
| `openId.enabled` | `false` | Puts the Envoy auth extension in front of the ingress routes. Does not change how the service authenticates. | `OMNI_EVENTS_OPENID_ENABLED` |
| `userInfoService.uri` | `http://userinfo-service:8080` (container: empty) | The user-info service, used only by `userInfoService` mode. | `OMNI_EVENTS_USER_INFO_SERVICE_URI` |
| `permissions.enabled` | `false` | Turns on publish permission checks. | `OMNI_EVENTS_PERMISSIONS_ENABLED` |
| `permissions.endpoint` | `http://permission-service:3000` (container: unset) | The permission service. Used only while checks are on. | `OMNI_EVENTS_PERMISSIONS_ENDPOINT` |
| `permissions.ttl_seconds` | `600` | How long a permission decision is cached, in seconds. | `OMNI_EVENTS_PERMISSIONS_TTL_SECONDS` |

**REST API**

| Helm value | Default | What it does | Env var |
|---|---|---|---|
| `rest.enabled` | `true` | Serves the REST API. With `false`, only gRPC is served. | `OMNI_EVENTS_REST_API_ENABLED` |
| `rest.maxRequestBytes` | `4194304` (4 MiB) | Largest REST request body; larger ones get `413`. Keep it well under the broker's message size limit ({ref}`Broker <eas-broker-message-size>`). | `OMNI_EVENTS_REST_MAX_REQUEST_BYTES` |
| `rest.corsAllowOrigins` | `[]` | Browser origins allowed to call the REST API directly, for example `https://app.example.com`. Empty allows none. Behind the chart's ingress, `httpProxy.corsPolicy` applies instead. | `OMNI_EVENTS_CORS_ALLOW_ORIGINS` |

**Capacity** ({ref}`Scaling <eas-scaling>`)

| Helm value | Default | What it does | Env var |
|---|---|---|---|
| `replicaCount` | `1` | Pod count while autoscaling is off. | |
| `resources` | requests `250m` / `256Mi`, limits `500m` / `512Mi` | CPU and memory per pod. | |
| `autoscaling.enabled` | `false` | Scales the pod count on CPU use. | |
| `autoscaling.minReplicas` / `maxReplicas` | `1` / `100` | The autoscaler's range. | |
| `autoscaling.targetCPUUtilizationPercentage` | `70` | Average CPU use the autoscaler aims for. | |

**Shutdown** ({ref}`Operations <eas-operations-shutdown>`)

| Helm value | Default | What it does | Env var |
|---|---|---|---|
| `shutdown.settleDelaySeconds` | `15` (container: `0`) | How long a stopping pod keeps serving so traffic moves off it first. | `OMNI_EVENTS_SHUTDOWN_SETTLE_DELAY_SECONDS` |
| `shutdown.drainWindowSeconds` | `5` (container: `30`) | Longest wait for publishes in progress to finish after the settle delay. | `OMNI_EVENTS_SHUTDOWN_DRAIN_WINDOW_SECONDS` |
| `shutdown.terminationGracePeriodSeconds` | `60` | Kubernetes' limit on pod shutdown. Must be at least settle + drain + 10. | |

**Ingress, Discovery, telemetry and tests**

| Helm value | Default | What it does |
|---|---|---|
| `httpProxy.*` | off | Contour ingress: host name, TLS, CORS and timeouts ({ref}`Deployment <eas-deployment-ingress>`). |
| `service.annotations` | `{}` | Annotations on the Kubernetes Service, for example the Discovery opt-in ({ref}`Deployment <eas-deployment-discovery>`). |
| `observability.*` | all off, log level `INFO` | Logs, access records, traces and metrics ({ref}`Monitoring <eas-monitoring>`). |
| `tests.*`, `smokeTest.*` | off | The chart's smoke tests ({ref}`Deployment <eas-deployment-smoke-tests>`). |

(eas-configuration-advanced)=
## Advanced tuning

Change these only for a specific need.

| Helm value | Default | What it does | Env var |
|---|---|---|---|
| `rabbitmq.channel_pool_size` | `25` (container: `100`) | Broker channels each pod keeps for publishing. Past this, publishes share channels; it is not a concurrency limit while overflow is on. | `OMNI_EVENTS_RABBITMQ_CHANNEL_POOL_SIZE` |
| `rabbitmq.channel_overflow_enabled` | `true` | With `false`, publishes beyond the pool wait up to `channel_wait_ms` and then fail. | `OMNI_EVENTS_RABBITMQ_CHANNEL_OVERFLOW_ENABLED` |
| `rabbitmq.channel_wait_ms` | `500` | How long a publish waits for a broker channel before failing. | `OMNI_EVENTS_RABBITMQ_CHANNEL_WAIT_MS` |
| `service.port` | `50051` | The gRPC port. Change `livenessProbe.grpc.port` and `readinessProbe.grpc.port` with it. The env var takes a bind address, `[::]:<port>`. | `OMNI_EVENTS_GRPC_PORT` |
| `rest.port` | `8000` | The REST port. | `OMNI_EVENTS_REST_PORT` |
| `service.type` | `ClusterIP` | The Kubernetes Service type. | |
| `service.grpc.healthCheckingEnabled` | `true` | Serves the gRPC health checks the chart's probes use. To turn it off, see {ref}`Replacing the gRPC probes <eas-operations-probes>`. | `OMNI_EVENTS_GRPC_HEALTH_CHECKING_ENABLED` |
| `service.grpc.reflectionEnabled` | `true` | Serves gRPC reflection, which lets tools such as `grpcurl` read the API schema without a token. Returns no event data. | `OMNI_EVENTS_GRPC_REFLECTION_ENABLED` |
| `service.grpc.capabilitiesEnabled` | `true` | Serves the Discovery listing, without a token. Needed for Discovery registration. | `OMNI_EVENTS_GRPC_CAPABILITIES_ENABLED` |
| `authContextTtl` | `1800` | How long the identity provider's signing keys are cached in `jwt` mode, in seconds. | `OMNI_EVENTS_AUTH_CONTEXT_TTL` |
| `livenessProbe`, `readinessProbe` | gRPC on `50051` | The pod's health probes. | |
| `secrets.csi.*` | off | Mounts secrets from an external store with the Secrets Store CSI Driver. | |
| `nodeSelector`, `tolerations`, `affinity`, `podAnnotations`, `podLabels` | empty | Standard pod placement and metadata. | |

(eas-configuration-leave-unchanged)=
## Leave unchanged

These exist for compatibility or fine control and rarely need changing:

| Helm value | Default | Env var |
|---|---|---|
| `rabbitmq.channel_client_limit` | `1` (container: `8`) | `OMNI_EVENTS_RABBITMQ_CHANNEL_CLIENT_LIMIT` |
| `rabbitmq.channel_pool_min_size` | `5` (container: `75`) | `OMNI_EVENTS_RABBITMQ_CHANNEL_POOL_MIN_SIZE` |
| `shutdown.drainPollIntervalSeconds` | `0.5` | `OMNI_EVENTS_SHUTDOWN_DRAIN_POLL_INTERVAL_SECONDS` |
| `openId.tokenVerificationType` | `jwt` (not used; `principalSource` chooses the mode) | `OMNI_EVENTS_TOKEN_VERIFICATION_TYPE` |
| `podSecurityContext`, `securityContext` | non-root, read-only root file system | |
| `serviceAccount.*` | created, no token mounted | |

`logging.level` and the `telemetry` block (`OMNI_EVENTS_TELEMETRY_ENABLED`) are deprecated; see {ref}`Monitoring <eas-monitoring-deprecated>`.
