<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(eas-monitoring)=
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
  serviceName: "event-aggregation-service"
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

(eas-monitoring-health)=
## Health checks

The chart's liveness and readiness probes call the gRPC health service on port `50051`.
For your own checks, `GET /api/v1beta/health` on the REST port returns `{"status":"healthy"}` without a token.

A ready pod is serving both APIs.
It does not tell you that the broker is accepting events; watch failed publishes for that (below).

(eas-monitoring-logs)=
## Logs

Logs go to the container's stdout only; collect them with your cluster's log agent.

| Helm value | Default | What it does | Env var |
|---|---|---|---|
| `observability.logging.level` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. | `OMNI_EVENTS_LOG_LEVEL` |
| `observability.logging.structured.enabled` | `false` | `true` writes each line as one JSON object with `timestamp`, `level`, `logger`, `message` and `service.name`. | `OMNI_EVENTS_STRUCTURED_LOGGING` |

While tracing is on, each log line carries the trace and span IDs, so you can go from a log line to its trace.

The service logs at `WARNING` when it refuses a request for a bad token or an oversized body, and at `ERROR` when a publish to the broker fails.
(eas-monitoring-traces)=
## Traces

| Helm value | Default | What it does | Env var |
|---|---|---|---|
| `observability.tracing.enabled` | `false` | Sends traces. Needs `endpoint.grpc`. | `OMNI_EVENTS_TRACING_ENABLED` |
| `observability.tracing.endpoint.grpc` | `""` | The collector's OTLP/gRPC address. | `OMNI_EVENTS_OTLP_TRACING_ENDPOINT` |
| `observability.tracing.samplingRatio` | `"1.0"` | Share of new traces kept, from `0` to `1`. | `OMNI_EVENTS_TRACE_SAMPLING_RATIO` |

Each REST request and gRPC call gets a span, named for its route, for example `POST /api/v1beta/events`, with a child span for each event it publishes.
A request that carries a W3C `traceparent` header joins the caller's trace.
Calls the service makes to the permission service and the user-info service join the same trace.
Health checks, the OpenAPI pages, gRPC reflection and the Discovery listing are not traced.

(eas-monitoring-metrics)=
## Metrics

| Helm value | Default | What it does | Env var |
|---|---|---|---|
| `observability.metrics.enabled` | `false` | Sends metrics. Needs `endpoint.grpc`. | `OMNI_EVENTS_METRICS_ENABLED` |
| `observability.metrics.endpoint.grpc` | `""` | The collector's OTLP/gRPC address. It may be the same as the tracing one. | `OMNI_EVENTS_OTLP_METRICS_ENDPOINT` |

| Metric | Type | What it measures | Attributes |
|---|---|---|---|
| `http.server.request.duration` | Histogram, seconds | Each REST request. | `http.request.method`, `http.route`, `http.response.status_code`, `error.type` (on `5xx`) |
| `rpc.server.duration` | Histogram, milliseconds | Each gRPC call. | `rpc.service`, `rpc.method`, `rpc.grpc.status_code`, `rpc.grpc.server_error` |
| `rpc.server.calls` | Counter | Each gRPC call. | as `rpc.server.duration` |

`rpc.grpc.server_error` is `"true"` when the status code points at the server rather than the client, for example `INTERNAL` or `UNAVAILABLE`.
A histogram's count gives the request rate.
Your metrics backend may rename these, for example to `http_server_request_duration_seconds`.
Health checks, the OpenAPI pages, reflection and the Discovery listing are not measured.

(eas-monitoring-what-to-watch)=
## What to watch

| Watch | Why |
|---|---|
| REST `5xx` rate and gRPC calls with `rpc.grpc.server_error="true"` | Server-side failures. |
| `401` and `403` rates (gRPC codes `16` and `7`) | A spike after a change usually means a token, claim or policy problem ({ref}`Troubleshooting <eas-troubleshooting-auth>`). |
| REST `413` rate | Publishers sending requests over the size limit. Oversized gRPC requests are refused before the service sees them, so only clients see those. |
| p99 request duration | Slow publishes usually mean a slow or overloaded broker. |
| `ERROR` log lines starting `Failed to publish an event` or `Failed to get a channel` | Events that did not reach the broker. |
| Pod restarts | Startup failures, usually the broker connection. |

```{important}
A publish that fails at the broker still returns HTTP `200` (gRPC `OK`).
The failure is in the response body, as a result with `success: false`.
Status-code metrics cannot see it, so alert on the service's `ERROR` log lines, and on the publishing clients' own failure counts.
Requests refused because a pod is shutting down write no `ERROR` line; only clients see them.
How clients handle these results is in the {api-guide}`API guide <publishing-events.html#error-handling>`.
```

(eas-monitoring-service-name)=
## Service name

`observability.serviceName` (default `event-aggregation-service`, env `OMNI_EVENTS_SERVICE_NAME`) is the name on traces, metrics and JSON log lines.
Metrics backends often show it as the `job` label, so update dashboards and alerts if you change it.
It does not change the name used in permission policies.

(eas-monitoring-header-forwarding)=
## Following a request across services

`observability.headers.forward` (env `OMNI_EVENTS_FORWARD_HEADERS`) lists request headers, such as `x-request-id`, that the service copies onto its calls to the permission service and the user-info service.
Use it to follow one request through those services' logs.
Credential headers such as `Authorization` and `Cookie` are never copied.
Do not list any other header that carries a credential, such as an API key.

(eas-monitoring-deprecated)=
## Deprecated settings

- The top-level `logging.level` still works when `observability.logging.level` is empty. Move it to `observability.logging.level`.
- The `telemetry` block (`telemetry.enabled`, `telemetry.otlp_tracing_endpoint`, `telemetry.otlp_metrics_endpoint`) applies only while both `observability.tracing.enabled` and `observability.metrics.enabled` are `false`. Replace it:

```yaml
# Before
telemetry:
  enabled: true
  otlp_tracing_endpoint: "<collector>:4317"
  otlp_metrics_endpoint: "<collector>:4317"

# After
observability:
  tracing:
    enabled: true
    endpoint:
      grpc: "<collector>:4317"
  metrics:
    enabled: true
    endpoint:
      grpc: "<collector>:4317"
```

`telemetry.otlp_logs_endpoint` is no longer used; logs are collected from stdout.
