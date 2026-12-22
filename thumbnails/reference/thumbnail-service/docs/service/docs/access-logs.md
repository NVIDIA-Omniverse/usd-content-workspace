(thumbnail-service-access-logs-access-logs)=
# Access logs

The orchestrator can emit a structured access record for every business REST and gRPC call.
Access logging is off by default; ordinary operational logs continue as described in
{ref}`Logging <thumbnail-service-observability-logging>`. The worker serves no API and emits no
access records.

Enable this feature when operators need to correlate the operation, its identifying parameters,
and its outcome with a request trace. The Thumbnail API documentation describes the API contract;
this page describes the access records produced by this implementation.

(thumbnail-service-access-logs-records)=
## Record format

Each record is one JSON line on stdout, with `type: "access"` and a nested `access` object.
It carries the same common fields as operational lines, including message, level, timestamp,
call site, resource attributes, and trace correlation. For example, with common fields abbreviated:

```json
{"level":"info","type":"access","access":{"transport":"REST","operation":"getThumbnails","endpoint":"GET /v1alpha/thumbnails","request":{"params":{"association_target_resource_address":"https://example.com/source.png"}},"response":{"status":200,"detail":{"item_count":0}}}}
```

`transport` is `REST` or `gRPC`. `operation` reuses the REST operation identifier on both transports.
A `HEAD` request reports the matching `GET` operation. `endpoint` contains the HTTP method and
matched route, or the complete gRPC method path. An unmatched REST request records its raw method
and path, excluding the query string, and omits `operation`. Unknown gRPC services, API versions,
and methods record their complete path with `UNIMPLEMENTED` and omit `operation`.

A request with a bearer token and parsed input includes `request.params`, even when validation or
a downstream call fails. A request rejected before parsing produces a call-level record without
`request`: missing bearer tokens, malformed inputs, and unknown routes or methods are examples.
`response.status` is the numeric HTTP status or gRPC code. `response.detail` is an object and is
omitted when empty; errors include a readable message when one is available. Parsing failures use
a safe error category and, when known, a field name instead of the rejected value. Other error
messages have recorded address credentials removed. Access-record text can therefore differ from
the error sent to the caller; logging does not change the caller's response. gRPC detail also
includes its status name in `code`, including `OK` on success. After parameters are recorded,
percent-encoded gRPC messages are decoded before recording them. Before parameters are recorded,
gRPC rejection messages use `Request rejected: {CODE_NAME}` to avoid copying untrusted input.
The service's fixed missing-authentication message takes precedence over that fallback.

(thumbnail-service-access-logs-operation-fields)=
## Operation fields

| Operation | Request parameters | REST response detail | gRPC response detail |
|---|---|---|---|
| `getThumbnails` | Association target address and present specification, dimension, encoding, transform, and crop filters | `item_count` | `item_count` (gRPC also `code`) |
| `createThumbnails` | Source address and each requested specification | Per-specification `message` on failure; empty list: `failed_count` and first failure message | Same fields (gRPC also `code`) |
| `associateThumbnail` | Thumbnail and target addresses, `target_type`, and specification | No detail on 204; `message` on error | `success`; `failure_kind` and `message` on reported failure (gRPC also `code`) |
| `disassociateThumbnail` | Thumbnail and target addresses and `target_type` | `removed_count`, `failed_count`, and failure `message` | Same fields (gRPC also `code`) |

Generation unwinds into one record per requested specification, in input order. A call producing
multiple records includes a zero-based `request.index`; a single record has no index. Repeated
specifications retain their own positions, so a failure is attributed to the correct occurrence.
A whole-call error appears on every item record. An empty specification list produces one record
with `failed_count` for the configured default sizes. A list beyond the supported bound produces
one record with the source address and rejection message, without logging its entries.

(thumbnail-service-access-logs-incomplete-calls)=
## Incomplete calls

Calls that end before their final status is available still emit exactly once, retaining parameters
already recorded. A REST disconnect records 499; this describes an abandoned call rather than a
response sent to the client. A gRPC cancellation records `CANCELLED` unless the timeout duration
from the request's `grpc-timeout` header has elapsed as measured by the server, in which case it
records `DEADLINE_EXCEEDED`. A panic records 500 over REST or `INTERNAL` over gRPC. Successful
gRPC records take their final status from response trailers.

The worker's association client also enforces its own timeout. If that client times out and its
cancellation ends the call before the server's locally measured deadline, the access record says
`CANCELLED`, even when the deadline is only just ahead. A `CANCELLED` record alone therefore does
not distinguish an explicit caller cancellation from a client-side timeout.

When the server's timeout ends the call, the access record reports status `4`
(`DEADLINE_EXCEEDED`), while the caller receives status `1` (`CANCELLED`) with the message
`Timeout expired`. Access logging does not change that response. The access classification
reflects the deadline as observed by the server; a timed-out worker association can therefore
have either access status.

Cancellation and deadline records retain the original request's `trace_id` and `span_id`, even
after request processing stops, when the console filter enables the request span. Use the quiet
filter described under {ref}`Volume and trace correlation <thumbnail-service-access-logs-volume>`
to preserve those identifiers.

(thumbnail-service-access-logs-never-recorded)=
## Data excluded from access records

Access records omit resource identities and free-form fields from request parameters. They also
exclude response bodies, thumbnail entries, and blob contents.
The service ignores mappings for `authorization`, `proxy-authorization`, `cookie`, and `set-cookie`.
Other headers selected through `ACCESS_LOG_HEADERS` can put caller-supplied data into every record
for the call, including identifiers or credentials if the caller sends them in a mapped header.

Resource addresses in parameters have their username, password, query string, and fragment
removed, including signed-access query parameters. The same removal
applies when an error echoes a recorded address, including after whitespace trimming or URL
normalization. A nonempty invalid or opaque address appears as
`[invalid resource address]`; an empty address stays empty.

REST access logging uses diagnostics supplied by the handler and passes the response body
directly to the caller. If a handler supplies no diagnostic, an error response with a body
uses a status-based message such as `Request rejected: HTTP 400`. For a whole-call
`CreateThumbnails` failure, logging uses up to 16 KiB to redact the diagnostic and keeps up
to 4096 Unicode characters of redacted text. If either limit is exceeded, every access record
for the call shows `[error message too long]`. If a signed address and an identity overlap in
a way that could expose part of either value, the record shows `[error message redacted]`.
These limits and substitutions apply only to the access record.

Resource addresses longer than 2048 Unicode characters appear as `[resource address too long]`
in both parameters and error echoes. This limit applies to the original address and its sanitized
URL serialization, which can grow through percent encoding. An oversized mapped header value
appears as `[header value too long]` using the same character limit. These logging limits do not
change request validation or the response sent to the caller.

Health and liveness probes, Swagger UI and its assets, the OpenAPI description, gRPC health,
reflection, discovery capabilities, and CORS preflight requests answered by the CORS policy are
silent even when access logging is enabled.

(thumbnail-service-access-logs-configuration)=
## Configuration

| Setting | Environment variable | Helm value | Default |
|---|---|---|---|
| Enable access records | `ACCESS_LOG_ENABLED` | `observability.logging.access.enabled` | `false` |
| Field-to-header map | `ACCESS_LOG_HEADERS` | `observability.logging.access.headers` | `{}` |
| Console filter | `RUST_LOG` | `observability.logging.level` | `info` |

The map is a JSON object of strings, mapping an access field name to a request header name.
Header names match case-insensitively. Each present, non-empty header is copied under `access` on
every record for that call, subject to the 2048-character limit; binary gRPC metadata keeps its
base64 wire form within that limit. Credential-header
mappings and reserved field names (`transport`, `operation`, `endpoint`, `request`, `response`)
are ignored with a startup warning naming each entry.

Malformed `ACCESS_LOG_HEADERS` fails startup while logging is enabled. When disabled, its value
is not parsed and cannot prevent startup. This differs from Permission Service, which warns and
continues without mapped header fields. The chart renders `ACCESS_LOG_HEADERS` only when enabled,
and configures access logs on the orchestrator only. Apply configuration changes through a Helm
upgrade so the orchestrator is recreated with the new environment.

(thumbnail-service-access-logs-helm)=
### Configuring access logs in the Helm chart

```yaml
observability:
  logging:
    level: "error,server=info,access=info"
    access:
      enabled: true
      headers:
        ip: x-forwarded-for
        ua: user-agent
        request_id: x-request-id
```

Follow the install and upgrade workflow in
{ref}`Thumbnail Service Configuration <thumbnail-service-deployment-thumbnail-service-configuration>`.

(thumbnail-service-access-logs-volume)=
## Volume and trace correlation

Size the log pipeline before enabling this feature on a busy deployment. Thumbnail reads can be
frequent, and generation can produce up to 1000 lines per call. The per-field size limits keep
oversized addresses and headers from being repeated in full on every line. The normal `info`
filter includes access records. For quieter operational output, use
`RUST_LOG=error,server=info,access=info`. Leaving out `server=info` disables the request span for
console logging and drops `trace_id` and `span_id` from access lines, including cancellation and
deadline records. Retaining the request's trace context for incomplete calls does not override
this filter. A filter such as `error` suppresses access records even when `ACCESS_LOG_ENABLED`
is true.

(thumbnail-service-access-logs-references)=
## References

- [tonic 0.14.6 timeout enforcement](https://docs.rs/tonic/0.14.6/src/tonic/transport/service/grpc_timeout.rs.html#41-60)
- [tonic 0.14.6 timeout status mapping](https://docs.rs/tonic/0.14.6/src/tonic/status.rs.html#644-646)
- [tonic 0.14.6 timeout message](https://docs.rs/tonic/0.14.6/src/tonic/status.rs.html#1093-1096)

(thumbnail-service-access-logs-see-also)=
## See also

- {ref}`Observability <thumbnail-service-observability-observability>`
- {ref}`Environment configuration reference <thumbnail-service-configuration-environment-configuration-reference>`
