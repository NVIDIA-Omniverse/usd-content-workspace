(thumbnail-service-observability-observability)=
# Observability

Both processes — the orchestrator and `task-worker` — are instrumented with [OpenTelemetry](https://opentelemetry.io/) for metrics and traces, and emit structured logs through a shared logging layer. This page describes what each process emits, how a single thumbnail becomes a single distributed trace, which log levels are used, and how to configure all of it through the Helm chart.

(thumbnail-service-observability-opentelemetry-overview)=
## OpenTelemetry Overview

Metrics and traces are exported over the **OTLP protocol (gRPC)** to a collector you supply, for example the [OpenTelemetry Collector](https://opentelemetry.io/docs/collector/). Export is driven entirely by the standard OpenTelemetry environment variables, which the chart injects from independent `observability.tracing.*` and `observability.metrics.*` values — each signal can point at its own collector:

- When `observability.tracing.enabled` is true and `observability.tracing.endpoint.grpc` is set, the chart sets `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_TRACES_EXPORTER`, `OTEL_TRACES_SAMPLER`, and `OTEL_TRACES_SAMPLER_ARG`. Otherwise `OTEL_TRACES_EXPORTER=none` is injected, so nothing attempts to reach a collector at `localhost:4317`.
- When `observability.metrics.enabled` is true and `observability.metrics.endpoint.grpc` is set, the chart sets `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` and `OTEL_METRICS_EXPORTER`. Otherwise `OTEL_METRICS_EXPORTER=none` is injected.
- Logs are unaffected by either signal and always continue to stdout.
- `OTEL_SDK_DISABLED=true` is a full kill switch: it also suppresses stdout logging, not just traces and metrics. To disable OTLP export while keeping logs, use the per-signal `enabled` flags instead — both default to `true` but take effect only once their endpoint is set.

All exported telemetry carries a common OpenTelemetry `Resource`: `service.name` (`thumbnail-service` or `thumbnail-task-worker`), `service.namespace` (`omniverse`), `service.version` (the compiled-in service version), and `service.instance.id`, which the chart always sets to the pod name through the downward API so replicas can be told apart. The chart deliberately does **not** inject `OTEL_SERVICE_NAME`: each binary passes its own name at startup, and a code-supplied name takes priority over the environment, so the variable would be ignored.

(thumbnail-service-observability-metrics)=
## Metrics

The two processes have different metric profiles. The worker exposes **service-specific** counters, gauges, and histograms describing conversion outcomes and the health of its consume stream. The service exposes transport metrics for its REST and gRPC surfaces and counters for association duplicate pruning. Its operational state is also reported in structured log lines (see {ref}`Log levels <thumbnail-service-observability-log-levels>`).

(thumbnail-service-observability-association-metrics)=
### Association metrics

The orchestrator exports these counters through its existing OTel metrics pipeline.

| Name | Type | Description |
|---|---|---|
| `thumbnail_association_duplicates_pruned_total` | Counter | Equivalent legacy target-side entries removed after successful association. An already absent key counts as removed. |
| `thumbnail_association_prune_failures_total` | Counter | Failed enumerations and individual removals during best-effort pruning. |

The pruned count should rise and flatten as duplicates drain. The failure rate should
stay near zero; a rise points to storage availability or caller permissions. Prune
failures leave the new association successful and are retried by later associates.

(thumbnail-service-observability-worker-metrics)=
### Worker metrics

Every worker metric is emitted twice: as an OpenTelemetry instrument on the global meter (exported over OTLP) and as Prometheus text on `GET /metrics` on the worker's probe port (`HEALTH_PORT`, default `8080`). The Prometheus endpoint always serves, whatever the OTLP configuration. Every label value is pre-registered at zero, so an absent class reads as `0` rather than as a missing series.

| Name | Type | Unit | Attributes | Description |
|---|---|---|---|---|
| `thumbnail_worker_outcomes_total` | Counter | messages | `outcome` = `success` \| `permanent_failure` \| `retryable_failure` | Generate messages by terminal outcome. |
| `thumbnail_worker_failures_total` | Counter | failures | `class` = `validation` \| `unsupported_processor` \| `credential` \| `source_missing` \| `download` \| `unsupported_format` \| `decode` \| `encode` \| `upload` \| `associate` | Failures by the pipeline stage that produced them, permanent and retryable alike. See {ref}`Failure classes <thumbnail-service-generation-pipeline-failure-classes>`. |
| `thumbnail_worker_conversion_duration_seconds` | Histogram | `s` | — (buckets `0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, +Inf`) | Elapsed time for messages that **reached conversion** — successes and `decode`/`encode`/`upload`/`associate` failures. Earlier rejections are excluded so fast rejects do not depress the distribution. |
| `thumbnail_worker_unacknowledged_deliveries` | Gauge | deliveries | — | Deliveries received but not yet acknowledged or negatively acknowledged (in flight plus withheld). Reset to `0` on every reconnect, because the broker redelivers everything unacknowledged. |
| `thumbnail_worker_nacks_total` | Counter | deliveries | `reason` = `retryable_failure` \| `early_redelivery` | Negative acknowledgements actually sent, by cause. |
| `thumbnail_worker_stream_recycles_total` | Counter | — | — | Deliberate consume-stream teardowns used to force redelivery — the fallback when a NACK cannot be delivered, and the circuit breaker after repeated early redeliveries. A healthy worker never recycles. |
| `thumbnail_worker_session_ends_total` | Counter | — | `cause` = `recycle` \| `token_expiring` \| `auth_refreshed` \| `queue_missing` \| `interrupted` | Consume sessions ended, by cause. |
| `thumbnail_worker_orphaned_blobs_total` | Counter | — | — | Uploaded thumbnails left unreferenced because the association was rejected permanently after the upload. The blob is not deleted; reconcile from the destination named in the accompanying error log. |
| `thumbnail_worker_stream_token_reconnects_total` | Counter | — | — | Stream reopens after a near-expiry token refresh produced a usable bearer. |

How to read them together:

- `thumbnail_worker_unacknowledged_deliveries` **rising** means retryable failures are accumulating faster than they retire and WorkerEventQueue is heading for its maximum length. Both an acknowledgement and a negative acknowledgement release a delivery, so the gauge reflects work genuinely in flight.
- Graph `thumbnail_worker_nacks_total` as a rate — `sum by (reason) (rate(thumbnail_worker_nacks_total[5m]))`. `retryable_failure` is the retry rate; a steady climb means a dependency is persistently failing. `early_redelivery` means the broker is redelivering ahead of the configured delay and the consumer is rejecting the redelivery without reprocessing it; sustained, that trips the circuit breaker. Failures climbing while NACKs flatline means settlements are not reaching the broker.
- Any sustained rise in `thumbnail_worker_stream_recycles_total` means negative acknowledgements are not getting through or the broker is ignoring the redelivery delay.
- A 1 Hz climb in `thumbnail_worker_stream_token_reconnects_total` means refresh is not clearing expiry — a sick identity provider, or a sidecar token file still inside its skew window.

These counters are per pod and reset on restart. Use them for outcome rates, WorkerEventQueue depth for backlog, and the Notification Service's dead-letter management for individual poison messages. There is no per-item task status to query.

(thumbnail-service-observability-generic-transport-metrics)=
### Generic transport metrics

The service applies shared REST and gRPC request-metrics middleware, which emits request metrics following the [OpenTelemetry HTTP](https://opentelemetry.io/docs/specs/semconv/http/http-metrics/) and [RPC](https://opentelemetry.io/docs/specs/semconv/rpc/rpc-metrics/) semantic conventions. They are exported over OTLP only; the service has no Prometheus scrape endpoint.

(thumbnail-service-observability-rest-metrics)=
#### REST metrics

Attributed with `http.request.method`, `http.route` (the matched route template, for example `/v1alpha/thumbnails`, never the raw path), `http.response.status_code`, and `network.protocol.version`:

| Name | Type | Unit | Description |
|---|---|---|---|
| `http.server.request.count` | Counter | `requests` | Total HTTP requests received. |
| `http.server.request.errors` | Counter | `errors` | Requests that returned a 4xx or 5xx status. |
| `http.server.request.duration` | Histogram | `s` | Duration of inbound requests from call entry to the start of the response. |
| `http.server.request.body.size` | Histogram | `By` | Request body size consumed by the handler. |
| `http.server.response.body.size` | Histogram | `By` | Response body size observed by the client. |

(thumbnail-service-observability-grpc-metrics)=
#### gRPC metrics

Attributed with `rpc.service`, `rpc.method`, and the final `rpc.grpc.status_code`. Every `ThumbnailService` method is known to the metrics layer up front, so no method is missing from the label set on first use:

| Name | Type | Unit | Description |
|---|---|---|---|
| `rpc.server.request.count` | Counter | `requests` | Total gRPC requests received. |
| `rpc.server.duration` | Histogram | `ms` | Duration of gRPC request handling. |
| `rpc.server.request.error.count` | Counter | `requests` | Requests that completed with a non-OK status. |

The worker's outbound calls (storage `Read`/`Write`, `AssociateThumbnail`) and the service's outbound calls (storage metadata, `Stat`, publishes) go through the matching client layers, which emit `rpc.client.*` spans and a `rpc.client.call.exception` warning for every failed attempt.

(thumbnail-service-observability-tracing)=
## Tracing

Tracing uses the same logging layer described above, bridged to OpenTelemetry. The service creates one server span per inbound REST request (named after the method and matched route) and one per gRPC RPC (named after the full method path, with the final status code); the worker creates one `thumbnail.generate` span per consumed message with child spans `thumbnail.download`, `thumbnail.convert`, `thumbnail.upload`, and `thumbnail.associate`. The storage-event consumer creates one `storage.event` span per delivery covering eligibility, fan-out, and the acknowledgement decision — ineligible deliveries are spanned too, so a skipped file is visible in the trace backend.

In both generation modes, the `source` field on `thumbnail.download` omits URL userinfo, query, and fragment. The span also omits the source's Storage resource identity, which can contain a signed URL. On a failed gRPC call, transport spans can include the peer's status message and any address it echoes.

(thumbnail-service-observability-distributed-tracing)=
### Distributed tracing

Distributed tracing **is supported** end to end. Both processes install the **W3C Trace Context** propagator, and trace context crosses every hop this service controls:

1. An inbound REST or gRPC request's `traceparent`/`tracestate` becomes the parent of the server span. With no valid context, a new root trace starts.
2. Every `omni.thumbnail.generate` event carries the publishing span's `traceparent` and `tracestate` in its message body (see {ref}`omni.thumbnail.generate <thumbnail-service-notifications-omni-thumbnail-generate>`).
3. The worker extracts that context and makes it the **remote parent** of its `thumbnail.generate` span, so the conversion appears in the same trace as the request or storage delivery that caused it.
4. The worker's outbound `AssociateThumbnail` call injects its context, so the service's server span for that RPC is a child of the worker's span.
5. Association-event publishes run as their own `thumbnail.association_event` span with the request as remote parent — not as a local descendant — so a slow publish never inflates the request span's exported duration.

**One thumbnail is therefore one trace**, from the API call or storage delivery through the queue, the conversion, and the association. Three consequences are worth knowing before tuning:

- **Traces span queue dwell.** A trace stays open from publish until the worker finishes, so its wall-clock duration includes queue wait. A backlogged worker produces long traces whose span durations sum to seconds — that is queue depth, not slow work.
- **Worker spans inherit the producer's sampling decision.** The sampler is always `parentbased_traceidratio`; the sampled flag travels in the trace context, so lowering `observability.tracing.samplingRatio` drops conversion spans for every request that was not sampled at the root. Sample for the volume of *conversions* you want to see, not the volume of API calls.
- **The first hop is storage's to add.** The storage service does not yet stamp `omni.storage.created` with trace context, so an event-driven thumbnail's trace starts at this service's `storage.event` span rather than at whatever wrote the source object. When storage starts sending one, both `traceparent` and `tracestate` are honored on that hop.

A message with absent or malformed trace context is processed normally and roots a new trace — telemetry is never a precondition for work. Oversized inbound `traceparent` values are refused with a single bounded warning and the delivery outcome is unchanged.

(thumbnail-service-observability-logging)=
## Logging

Optional API access records are described in {ref}`Access logs <thumbnail-service-access-logs-access-logs>`. They are disabled by default and use the same structured output pipeline.

Logs are written to **stdout as structured JSON**. Each record carries `trace_id` and `span_id` when a span is active, so a log pipeline that also ingests traces (for example Loki alongside Tempo) can pivot between the two. There is no pretty/text mode, and no logs-only toggle: the only way to suppress stdout logging is `OTEL_SDK_DISABLED=true` (see {ref}`OpenTelemetry Overview <thumbnail-service-observability-opentelemetry-overview>`), which also disables traces and metrics. The chart selects stdout with `OTEL_LOGS_EXPORTER=console`.

Log filtering uses `RUST_LOG` (Helm `observability.logging.level`): a level (`info`, `debug`), or comma-separated `<component>=<level>` pairs to set the level per component. When `RUST_LOG` is unset or unparseable the effective level is `info`; a typo never prevents startup.

(thumbnail-service-observability-log-levels)=
### Log levels

Both binaries use the standard log levels with these conventions:

- **`error`** — Failures that need investigation or leave state behind. Examples: a generate message permanently rejected (`Permanently rejecting a generate message`, naming destination and failure class — the only durable trace of a poison message before it is acknowledged); an uploaded thumbnail left orphaned by a permanent association rejection; a consume stream interrupted (`Consume stream interrupted; reconnecting`); a token refreshed and rejected again; the early-redelivery circuit breaker firing; a rollback of an association write that itself failed (names the address and key to reconcile by hand); a generated blob that could not be deleted after its metadata was removed.
- **`warn`** — Degraded but self-healing conditions. Examples: a retryable failure being scheduled for spaced redelivery; the NACK deferral bound reached; an unknown event type on a durable queue; a stored association entry skipped because it has no thumbnail address; a partial thumbnail list returned; the storage-event consumer at its concurrency bound (`[BACKPRESSURE]`); CORS enabled with no usable origins; an association-event publish skipped because no aggregation endpoint is configured.
- **`info`** — Lifecycle and operator-visible state. Examples: listener bind confirmations (`[HTTP] Server listening on …`, `[GRPC] Server listening on …`); durable queue provisioning (`[PROVISION] Durable queue created` / `already existed`); consume stream established; `Thumbnail generated and associated` with elapsed milliseconds; token refreshed and reconnecting; the storage-deleted sweep summary (`N succeeded, M failed, K blobs left as caller-owned`); the periodic StorageEventQueue `[STATS]` line every 300 s (totals, filtered, active/capacity, unacknowledged, deferred, stream age, time since last delivery); `[SHUTDOWN]` messages during drain.
- **`debug`** — Per-request diagnostics. Examples: `Skipping CREATE event` with the ineligibility reason; the resolved conversion specification; storage metadata retry attempts (`[RETRY] <op> attempt i/n failed`, demoted from `warn` because the client trace layer already reports each failed attempt); association recorded by the service; source object read and thumbnail object written.
- **`trace`** — Reserved. Neither binary emits trace-level records of its own; the level is wired up for dependencies.

`info` is the recommended steady-state level; raise it to `debug` for focused troubleshooting — in particular, CREATE skip reasons are only visible at `debug`.

(thumbnail-service-observability-configuring-observability-with-the-helm-chart)=
## Configuring Observability with the Helm Chart

The root `observability` key controls logging, metrics, and tracing. The chart applies these settings to the orchestrator in both modes and to the worker when `thumbnailWorker.enabled` is true in asynchronous mode. It sets `RUST_LOG` and the `OTEL_*` variables listed in the overview. Only the orchestrator emits REST and gRPC access logs.

(thumbnail-service-observability-helm-values-reference)=
### Helm values reference

| Value | Default | Description |
|---|---|---|
| `observability.logging.level` | `"info"` | `RUST_LOG` filter for both binaries: a level (`info`, `debug`), or comma-separated `<component>=<level>` pairs to set the level per component. |
| `observability.logging.access.enabled` | `false` | Business REST/gRPC access records, orchestrator only. See {ref}`Access logs <thumbnail-service-access-logs-access-logs>`. |
| `observability.logging.access.headers` | `{}` | Access field-to-request-header map, rendered as JSON only when enabled. |
| `observability.headers.forward` | `[]` | Incoming request-header names copied to Storage and Notifications calls. Renders `FORWARD_HEADERS` on the orchestrator only; service-owned headers take precedence. |
| `observability.headers.forwardToWorker` | `[]` | Subset of `forward` persisted in generate events. Renders `FORWARD_HEADERS_TO_WORKER` on the orchestrator only; the worker receives headers from each event. |
| `observability.tracing.enabled` | `true` | Takes effect only when `observability.tracing.endpoint.grpc` is also set; otherwise the trace exporter is set to `none`. |
| `observability.tracing.endpoint.grpc` | `""` | OTLP/gRPC collector endpoint for trace spans, for example `http://otel-collector:4317`. |
| `observability.tracing.samplingRatio` | `"0.1"` | Sampling ratio for `parentbased_traceidratio` sampling, `0.0`–`1.0`. `0.1` samples 10 % of root traces. |
| `observability.metrics.enabled` | `true` | Takes effect only when `observability.metrics.endpoint.grpc` is also set; otherwise the metrics exporter is set to `none`. |
| `observability.metrics.endpoint.grpc` | `""` | OTLP/gRPC collector endpoint for metrics. Independent of `observability.tracing.endpoint.grpc` — each signal can point at its own collector. |
| `observability.resourceAttributes` | `""` | Additional `key=value,key2=value2` pairs appended to `OTEL_RESOURCE_ATTRIBUTES`. `service.instance.id` is always set to the pod name and need not be listed. |

(thumbnail-service-observability-example-export-metrics-and-traces)=
### Example: export metrics and traces

The following values block points both exporters at a collector inside the cluster, raises the log level for focused troubleshooting, and samples half of all root traces:

```{code-block} yaml
:caption: thumbnail-values.yaml

observability:
  logging:
    level: "debug"
  tracing:
    enabled: true
    endpoint:
      grpc: "http://otel-collector.observability.svc.cluster.local:4317"
    samplingRatio: "0.5"
  metrics:
    enabled: true
    endpoint:
      grpc: "http://otel-collector.observability.svc.cluster.local:4317"
  resourceAttributes: "deployment.environment=production"
```

(thumbnail-service-observability-additional-environment-variables)=
### Additional environment variables

The OpenTelemetry SDK honors its [standard environment variables](https://opentelemetry.io/docs/specs/otel/configuration/sdk-environment-variables/) beyond the ones the chart exposes as first-class values — for example `OTEL_EXPORTER_OTLP_HEADERS` or `OTEL_METRIC_EXPORT_INTERVAL`. Inject them through each component's `extraVars` map when a deployment needs to authenticate to a managed collector or tune an interval the chart doesn't surface:

```{code-block} yaml
:caption: thumbnail-values.yaml

thumbnailService:
  extraVars:
    OTEL_EXPORTER_OTLP_HEADERS: "authorization=Bearer <token>"
thumbnailWorker:
  extraVars:
    OTEL_EXPORTER_OTLP_HEADERS: "authorization=Bearer <token>"
```

(thumbnail-service-observability-request-header-forwarding)=
## Request header forwarding

The orchestrator can copy selected incoming REST and gRPC headers to storage and
notifications calls. Both lists default to empty:

```yaml
observability:
  headers:
    forward: [x-request-id]
    forwardToWorker: [x-request-id]
```

`forward` sets `FORWARD_HEADERS`, a comma-separated list matched case-insensitively.
It covers storage reads, Stat, association writes and deletes, generate publishes,
and the association notifications published after the response. Values retained by
the outbound budget, including multiple values for one name, are copied unchanged
except that the outgoing
`user-agent` combines a forwarded value with the gRPC client's identification.
An absent header is omitted.
Headers the service sets itself keep their values: forwarding cannot override the
outbound credential, storage cache policy, or active trace context.

Every outbound Storage call, Notifications publish and worker callback has an
8192-byte total metadata budget. The service accounts for its credentials, tracing
and other owned fields, plus transport overhead, before deciding which forwarded
values fit. Each field counts its name and encoded value bytes plus 32 bytes;
repeated values count separately. This budget is fixed and has no Helm setting.
The limit also applies with both forwarding lists empty: caller bearer tokens used
for Storage calls and service-identity credentials still count. The capacity available
for a credential depends on the RPC route, tracing fields, other required metadata
and transport overhead, so there is no fixed token-size allowance.

Selection uses lowercase header names in lexical order and each name's values in
their original order. A value that does not fit is omitted whole; retained values
are not shortened or combined except for the user-agent behavior above. Capacity is recalculated for each attempt,
including a reissue with a refreshed credential. An omission on one call does not
change the original captured headers or the subset stored in generate events.
If owned metadata and transport overhead alone exceed the budget, the call fails
locally without removing authentication or trace context. A receiving service with
a smaller limit can still reject a bounded call.

An affected outbound attempt emits one warning with the total omitted-value count
and at most eight examples containing names, reasons and byte counts. Names longer
than 64 characters are truncated; values are never logged. Outbound-budget warnings
are separate from the queue warnings described below. Use compact correlation
identifiers so they leave capacity for the service's own headers.

`forwardToWorker` sets `FORWARD_HEADERS_TO_WORKER` and must be a subset of `forward`.
Only this subset is persisted in the generate event and forwarded on the worker's
storage download, upload, and `AssociateThumbnail` calls. The receiving orchestrator
then applies its own `forward` list to those headers. The worker does not read either
configuration variable. Storage-created work has no inbound headers to persist.

Startup rejects `authorization`, `proxy-authorization`, `cookie`, and `set-cookie` in
`forwardToWorker`, regardless of case. The publisher omits these names from event bodies,
and the worker discards them if it reads an older event. Immediate outbound calls still
use their configured credentials. Keep custom headers containing secrets out of this list.
Use a correlation header such as `x-request-id`. A client-attribution header such as
`x-forwarded-for` would attribute the worker's calls to the original caller.

Startup rejects invalid names and names owned by HTTP/gRPC: `connection`, `keep-alive`,
`proxy-connection`, `te`, `transfer-encoding`, `upgrade`, `host`, `content-length`,
`content-type`, and every `grpc-` name. These describe the outbound transport or
protocol framing, which the client must construct itself. A worker-listed name absent
from `forward` also fails startup.

Queue forwarding accepts at most 16 values, each UTF-8 and at most 1024 bytes, within
an 8 KiB total header-list budget. Each entry counts its name and value in bytes plus
32 bytes of overhead. This bounds the event's forwarded subset independently of
each later outbound call's total budget. Invalid
or oversized entries are skipped. The publisher reports omissions once per originating
request, even when that request creates multiple generate events; the worker reports
omissions once per parsed event. Warnings report the total omission count and at most
eight examples with names, reasons, and available byte counts; names longer than
64 characters are truncated, and header values are never logged. The examples may
not describe every omitted entry. Malformed forwarding data does not reject otherwise valid work.
Immediate request forwarding uses the total RPC budget without the queue's
additional UTF-8, per-value and value-count limits. Headers retained in an event
can still be omitted from an outbound call when that call has less available space.

Header forwarding is separate from distributed tracing. Do not list `traceparent` or
`tracestate` in either forwarding list: tracing propagates them together through
requests and generate events independently. Listing `tracestate` independently can pair
an incoming state with a newly generated trace parent.

(thumbnail-service-observability-references)=
## References

- [OpenTelemetry](https://opentelemetry.io/) — the metrics and tracing standard both processes instrument
- [OpenTelemetry Collector](https://opentelemetry.io/docs/collector/) — the collector both exporters send OTLP to
- [OpenTelemetry HTTP semantic conventions](https://opentelemetry.io/docs/specs/semconv/http/http-metrics/) — REST request-metric attributes
- [OpenTelemetry RPC semantic conventions](https://opentelemetry.io/docs/specs/semconv/rpc/rpc-metrics/) — gRPC request-metric attributes
- [OpenTelemetry SDK environment variables](https://opentelemetry.io/docs/specs/otel/configuration/sdk-environment-variables/) — the standard `OTEL_*` variables both binaries honor
- [W3C Trace Context](https://www.w3.org/TR/trace-context/) — the propagation format both processes use for distributed tracing

(thumbnail-service-observability-see-also)=
## See also

- {ref}`Conformance and smoke tests <thumbnail-service-conformance-and-smoke-tests-conformance-and-smoke-tests>` — the next topic: the standalone test binaries that verify a deployment.
- {ref}`Thumbnail generation worker <thumbnail-service-generation-pipeline-thumbnail-generation-worker>` — the pipeline stages and failure classes the worker metrics are labeled with, and the `/healthz`, `/readyz`, `/metrics` probe surface.
- {ref}`Storage event consumption <thumbnail-service-event-consumption-storage-event-consumption>` — the `[STATS]`, `[BACKPRESSURE]`, and `[PROVISION]` log lines that carry the service-side consumer's state.
- {ref}`Service notifications <thumbnail-service-notifications-service-notifications>` — how trace context rides the `omni.thumbnail.generate` message.
- {ref}`Troubleshooting <thumbnail-service-troubleshooting-troubleshooting>` — which metric or log line to look at for each symptom.
- {ref}`Thumbnail Service Configuration <thumbnail-service-deployment-thumbnail-service-configuration>` — the full Helm chart reference including `observability` in its wider context.
