<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(eas-operations)=
# Operations

(eas-operations-config-changes)=
## Changing configuration

Edit your values file and upgrade the release, keeping every values file you installed with, in the same order:

```bash
helm lint ./event-aggregation-service -f event-aggregation-values.yaml
helm upgrade event-aggregation-service ./event-aggregation-service \
  --namespace storage-apis -f event-aggregation-values.yaml
```

A change to a setting the pods read, such as the service, broker or telemetry settings, replaces the pods in a rolling update.
Ingress, autoscaling and test settings take effect without a restart.

(eas-operations-shutdown)=
## Rollouts and pod shutdown

When a pod is stopped, for a rollout, a scale-down or a node drain, it shuts down in three steps:

1. **Settle** (`shutdown.settleDelaySeconds`, 15 s): the pod keeps serving normally while load balancers stop sending it traffic.
2. **Drain** (`shutdown.drainWindowSeconds`, up to 5 s): it waits for publishes in progress to finish. This usually takes milliseconds.
3. **Stop** (up to about 10 s): both APIs stop and the broker connection closes.

`shutdown.terminationGracePeriodSeconds` (60 s) is Kubernetes' limit for all three, and the chart enforces:

```text
terminationGracePeriodSeconds >= settleDelaySeconds + drainWindowSeconds + 10
```

What to expect:

- Each pod takes at least 15 s to stop, so a rollout takes at least 15 s per pod.
- Publishers can still see a dropped connection during a rollout. They should retry with backoff; see the {api-guide}`API guide <publishing-events.html#retry-logic>`.
- The ingress does not retry requests. Setting `settleDelaySeconds: 0` makes pods stop faster but can drop requests that load balancers still send to a stopping pod.
- Leave grace time above the minimum if clients hold REST connections open or the broker is slow to disconnect. The defaults leave 30 s spare.

(eas-operations-probes)=
## Replacing the gRPC probes

The chart's probes use the gRPC health service.
To turn it off (`service.grpc.healthCheckingEnabled: false`), replace both probes with HTTP probes in the same change, or the chart refuses to render:

```yaml
service:
  grpc:
    healthCheckingEnabled: false
rest:
  enabled: true
livenessProbe:
  grpc: null
  httpGet:
    path: /api/v1beta/health
    port: http
readinessProbe:
  grpc: null
  httpGet:
    path: /api/v1beta/health
    port: http
```

The HTTP probes need the REST API on.
They lose only the check that the gRPC port is serving.

(eas-operations-upgrade)=
## Upgrading

Upgrade with the same `helm upgrade` command as for a configuration change, using the new chart.
Pods are replaced one at a time, and publishing continues if you run at least two.
To roll back, run `helm rollback event-aggregation-service -n storage-apis`.

Read the steps below for each version you upgrade past.

(eas-operations-upgrade-1-8)=
### From 1.7 to 1.8

- **gRPC event types.** gRPC now refuses an `event_type` that is not letters, digits, `.`, `_` or `-`, as REST already did. A gRPC batch containing one, for example a type with `/`, is refused whole with `INVALID_ARGUMENT`. Check your gRPC publishers' event types first.
- **Log level.** Move `logging.level` to `observability.logging.level`. The old value still works for now.
- **Log export.** Logs are no longer sent to the OpenTelemetry collector, even with tracing or metrics on. Collect them from stdout.
- **Telemetry settings.** The `telemetry` block is deprecated. Move to `observability.tracing` and `observability.metrics` ({ref}`Monitoring <eas-monitoring-deprecated>`).
- **On/off values.** The `observability` switches now read quoted `"false"` and `"0"` as off. Check any quoted values you set.
- **New optional settings.** Structured logs, access records, header forwarding, trace sampling, the service name, and switches for gRPC health checks, reflection and the Discovery listing. All default to the previous behaviour.

(eas-operations-upgrade-1-7)=
### From 1.6 to 1.7

- **Event limits.** An event type may be at most 256 characters, a resource ID at most 2048, and an event's message at most 64 KiB as JSON. Larger events are refused. Check your publishers' largest events first.
- **Browser access.** For direct access, without the chart's ingress, the REST API now answers browsers only from the origins in `rest.corsAllowOrigins`. Add your web apps' origins there.

(eas-operations-upgrade-earlier)=
### From releases before 1.6

- **Request size limit.** REST requests over 4 MiB get `413`. Check your largest payloads, or raise `rest.maxRequestBytes` together with the broker's limit ({ref}`Broker <eas-broker-message-size>`).
- **Shutdown settings.** With the default settle and drain, a grace period under 30 s fails the install. Pods take about 15 s longer to stop.
- **Identity claims.** Tokens whose identity claim is missing or empty get `401`. Check that your callers' tokens carry the claim set in `openId.principalIdClaim`.
- **Error order.** A request with a bad token gets `401` even if its body is also invalid.
