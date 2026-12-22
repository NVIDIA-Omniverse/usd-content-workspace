<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-monitoring)=
# Monitoring

The service writes logs to stdout and sends traces and metrics to an OpenTelemetry collector over OTLP/gRPC.
All of it is set in the chart's `observability` block:

```yaml
observability:
  logging:
    level: ""            # Empty means INFO.
    structured:
      enabled: false     # true: one JSON object per log line.
    access:
      enabled: false     # API access records; see the Access records page.
      headers: {}
      operations:
        include: []
        exclude: []
  serviceName: "event-consumer-service"
  tracing:
    enabled: false
    endpoint:
      grpc: ""           # For example "http://otel-collector.observability.svc:4317".
    samplingRatio: "1.0"
  metrics:
    enabled: false
    endpoint:
      grpc: ""
  headers:
    forward: []
```

Switches take `true` or `false` (also `yes`/`no`, `on`/`off`, `1`/`0`); other values fail the install.
Access records are described in {ref}`Access records <ecs-access-logs>`.

(ecs-monitoring-health)=
## Health checks

The chart's probes call the gRPC health service on port `50051`.
Liveness fails only when the process stops responding; a full pod stays live.
Readiness, checked every 3 seconds, fails while the pod starts, while it drains on shutdown, and when its free stream slots fall below `rabbitmq.readiness_min_available_channels`.
An unready pod keeps serving the streams it already has.

For your own checks, `GET /api/v1/health` or `GET /api/v1beta/health` on the REST port returns `{"status":"healthy"}` without a token.
`GET /api/v1beta/metrics/channel-pool` returns one pod's load in stream slots, also without a token:

```console
$ kubectl -n <namespace> port-forward deploy/<deployment> 8000:8000
$ curl -s http://localhost:8000/api/v1beta/health
{"status":"healthy"}
$ curl -s http://localhost:8000/api/v1beta/metrics/channel-pool
{"utilization_percent":10,"channels_in_use":75,"channels_total":720}
```

Both `channels_*` fields count streams, not broker channels: `channels_total` is the streams the pod takes before it reports not ready.

(ecs-monitoring-turning-off-grpc-health-checking)=
### Turning off gRPC health checking

To set `service.grpc.healthCheckingEnabled: false`, replace both probes in the same override, or the chart refuses to render:

```yaml
service:
  grpc:
    healthCheckingEnabled: false
  rest:
    enabled: true
livenessProbe:
  grpc: null
  httpGet:
    path: /api/v1/health
    port: http
readinessProbe:
  grpc: null
  httpGet:
    path: /api/v1/health
    port: http
```

The REST health path answers `200` whenever the REST server is up.
A readiness probe on it never marks a starting, draining or full pod unready, so new streams can land there.

(ecs-monitoring-logs)=
## Logs

Logs go to stdout only, never over OTLP; collect them with your cluster's log agent.

| Helm value | Default | What it does |
|---|---|---|
| `observability.logging.level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`, for the service and the channel-pool autoscaler. |
| `observability.logging.structured.enabled` | `false` | `true` writes each line as one JSON object with `timestamp`, `level`, `logger`, `message` and `service.name`. |

While tracing is on, service log lines carry the trace and span IDs, so you can go from a log line to its trace.
Logs and spans name an error's type, such as `ConnectionResetError`, not its message text.
Logs, traces and metrics never carry an event's body, its resource, a storage path or a reconnect token; access records can carry folder paths ({ref}`Access records <ecs-access-logs-format>`).
A durable `queue_id` appears as written, so keep personal data out of queue IDs.

(ecs-monitoring-finding-a-non-durable-stream)=
### Finding a non-durable stream

Logs, traces and metrics name a non-durable stream by a reference, `sha256-` plus 12 hex characters, often as `queue_ref`.
To find the stream behind a reconnect token a client reports, compute its reference:

```console
$ printf '%s' '<reconnect-token>' | sha256sum | cut -c1-12
3f9a0c1b2d4e
```

Then search your logs and traces for `sha256-3f9a0c1b2d4e`.
It is the same on every pod and across restarts.

(ecs-monitoring-traces)=
## Traces

| Helm value | Default | What it does |
|---|---|---|
| `observability.tracing.enabled` | `false` | Sends traces. Needs `endpoint.grpc`. |
| `observability.tracing.endpoint.grpc` | `""` | The collector's OTLP/gRPC address. |
| `observability.tracing.samplingRatio` | `"1.0"` | Share of new traces kept, from `0` to `1`. |

Each REST request and gRPC call gets one span, named for its route, for example `GET /api/v1beta/events/stream`.
Refused requests, such as a `401`, are traced too.
A request with a W3C `traceparent` header joins the caller's trace, and so do the service's calls to the permission service, the user-info service and the Storage API.

Each consume stream and dead-letter browse stream also gets a span for its whole life.
Its spans carry `queue_ref` (non-durable) or `queue_id` (durable), `message_count` when the stream ends, and one `message_streamed` event per message sent, with its event types and size.

Health checks, the OpenAPI pages, gRPC reflection and the Discovery listing are not traced.

(ecs-monitoring-metrics)=
## Metrics

| Helm value | Default | What it does |
|---|---|---|
| `observability.metrics.enabled` | `false` | Sends metrics. Needs `endpoint.grpc`. |
| `observability.metrics.endpoint.grpc` | `""` | The collector's OTLP/gRPC address. It may be the same as the tracing one. |

| Metric | Type | What it tells you |
|---|---|---|
| **gRPC server metrics (both notification services)** | | |
| `rpc.server.calls` | Counter | Finished gRPC calls, by `rpc.method`, `rpc.grpc.status_code` and `rpc.grpc.server_error`. |
| `rpc.server.duration` | Histogram, ms | Duration of non-streaming calls. |
| `rpc.server.stream.duration` | Histogram, s | Lifetime of streams. A client ending its stream is `CANCELLED`, not a server error. |
| `rpc.server.active_requests`, `active_methods`, `active_responses` | UpDownCounter | gRPC calls in progress. |
| `rpc.server.request.size`, `response.size`, `requests_per_rpc`, `responses_per_rpc` | Histogram | Message sizes and counts per call. |
| **REST** | | |
| `http.server.request.duration` | Histogram, s | REST requests other than streams, by `http.route` and `http.response.status_code`. |
| `http.server.stream.duration` | Histogram, s | Lifetime of REST (SSE) streams. |
| `sse.server.*` | Various | SSE streams open, opened and ended in error, their lifetime, and frames sent. |
| **Event delivery** | | |
| `events_by_type_total` | Counter | Events handed to client streams, by `event_type`. |
| `events_processed_successfully_total`, `events_processing_failed_total` | Counter | Events delivered, and events that could not be sent (should stay zero). |
| `event_processing_duration_ms` | Histogram, ms | Time from reading an event off the broker to handing it to the stream. |
| `client_nacks_total` | Counter | Messages clients rejected on acknowledged durable streams; each brings a message closer to dead-lettering. |
| **Capacity** (by `pool`: `non_durable` or `durable`) | | |
| `channel_pool.total_client_count` | Gauge | Open consume streams on the pod. |
| `channel_pool.max_client_capacity` | Gauge | The pod's target stream count; it reports unready a little before this. |
| `channel_pool.*_channel_count`, `max_pool_size`, `channel_client_limit` | Gauge | Broker channels open, in use and free; configured channels and streams per channel. |
| `channel_pool.admission.admitted_total` | Counter | Non-durable streams admitted, by `class` (`re_routable` or `pinned`). |
| `channel_pool.admission.shed_total` | Counter | Non-durable streams refused, by `reason`: `shed_threshold`, `memory_cap`, `pool_exhausted` or `draining`. |
| **Durable-queue permissions** | | |
| `durable_queue.events_denied_total` | Counter | Durable events removed because the consumer lacks permission, by `event_type` and `reason`. |
| `durable_queue.consume_grant_gaps_total` | Counter | Storage permissions, by `action`, that a durable consumer lacked when its stream opened. Only with `rabbitmq.managementApi.enabled: true`. |
| **Permission cache** (with `permissions.storage_permissions.enabled`) | | |
| `cache.hydrate.source`, `cache.hydrate.latency` | Counter, Histogram (ms) | Folder-permission lookups missing from pod memory, by `source` (`redis` or `storage_api`). |
| `cache_writer.drops` | Counter | With `redis.enabled`: Redis cache writes dropped because the buffer was full. |
| `cache_writer.*` (others) | Various | With `redis.enabled`: write buffer depth, writes sent, and writes never sent. |

No metric names a principal; only `cache_writer` metrics name a queue, by `queue_ref`.
A histogram's count gives the rate.
Your metrics backend may rename these, for example to `rpc_server_calls_total`.
Health checks, the OpenAPI pages, reflection and the Discovery listing are not measured.

(ecs-monitoring-what-to-watch)=
## What to watch

| Signal | Alert idea | Read |
|---|---|---|
| `rpc.server.calls` with `rpc.grpc.server_error="true"`; REST `5xx` | Sustained rise over baseline | {ref}`Troubleshooting <ecs-troubleshooting>` |
| `channel_pool.admission.shed_total` | Any sustained rate | {ref}`Capacity <ecs-capacity>` |
| Free slots: `max_client_capacity` minus `total_client_count`, `pool="non_durable"`, summed | Below `channelPoolAutoscaling.minAvailableCapacity` (default `800`) at `maxReplicas` | {ref}`Capacity <ecs-capacity>` |
| Pods not Ready, or restarting | Longer than a few minutes; any crash loop | {ref}`Troubleshooting <ecs-troubleshooting>` |
| `durable_queue.events_denied_total{reason="missing_storage_grant"}` | Any increase | {ref}`Authentication <ecs-authentication>` |
| `client_nacks_total`; dead-letter queue depth in RabbitMQ | Steady growth | {ref}`Dead-letter queue <ecs-dead-letter-queue>` |
| `events_processing_failed_total`, `cache_writer.drops` | Any increase | {ref}`Troubleshooting <ecs-troubleshooting>` |

```{note}
A refused non-durable stream returns REST `503` or gRPC `RESOURCE_EXHAUSTED`, which counts as a server error.
Use `channel_pool.admission.shed_total` to tell capacity refusals from faults.
```

(ecs-monitoring-service-name)=
## Service name

`observability.serviceName` (default `event-consumer-service`) is the name on traces, metrics and JSON log lines.
Metrics backends often show it as the `job` label, so update dashboards and alerts if you change it.
It does not change the name used in permission policies.

(ecs-monitoring-header-forwarding)=
## Following a request across services

`observability.headers.forward` lists request headers, such as `x-request-id`, that the service copies onto its calls to the permission service, the user-info service and the Storage API.
Credential headers such as `Authorization` and `Cookie` are never copied.
Do not list any other header that carries a credential, such as an API key.

(ecs-monitoring-deprecated)=
## Deprecated settings

- The top-level `logging.level` still works when `observability.logging.level` is empty. Move it to `observability.logging.level`.
- The `telemetry` block applies only while both `observability.tracing.enabled` and `observability.metrics.enabled` are `false`, and ignores `samplingRatio`. Replace `telemetry.enabled` with those two switches, and `telemetry.otlp_tracing_endpoint` and `telemetry.otlp_metrics_endpoint` with each signal's `endpoint.grpc`. `telemetry.otlp_logs_endpoint` is ignored.
