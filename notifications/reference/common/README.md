# notification-common

Shared Python library (>= 3.12) for NVIDIA Omniverse notification services. It
provides the reusable infrastructure those services compose into a running
process:

- gRPC and REST (FastAPI) server scaffolding with a shared startup/shutdown flow
- RabbitMQ connection, channel pooling, and publishing helpers
- Authentication and permission middleware for both gRPC and REST
- A shared aiohttp HTTP client and Redis client
- OpenTelemetry tracing and metrics exported over OTLP, logging to stdout as
  text or JSON, correlated with traces, API access logs for both servers, and
  request-header forwarding and W3C trace context on calls to other Omniverse
  services (see [Observability](#observability))

On `SIGTERM`/`SIGINT` the library owns the whole shutdown sequence for both
servers: it holds for an optional endpoint-settle delay
(`OMNI_EVENTS_SHUTDOWN_SETTLE_DELAY_SECONDS`, default `0`) during which the
process keeps serving normally, then drains the non-durable channel pool, then
stops the gRPC and REST servers together. Deployments must size
`terminationGracePeriodSeconds >= settle delay + drain window + REST teardown
tail`. The `shutdown_*` settings and the rationale for each are documented
beside their definitions in
[`notification_common/config/common_settings.py`](notification_common/config/common_settings.py).

To build and install the library from this source tree, see
[`BUILDING.md`](BUILDING.md).

## Authentication and Permissions Configuration

The library exposes its auth model through `pydantic-settings`. All environment
variables are prefixed with `OMNI_EVENTS_`. Authentication is configured on
`AuthSettings` (`auth_settings`); permission checks are configured on
`CommonSettings` (`common_settings`).

### `principal_source`

`principal_source` (env `OMNI_EVENTS_PRINCIPAL_SOURCE`) is the single
first-class setting that selects how a caller's identity is derived and whether
a token is required. `auth_settings.authentication_enabled()` returns `true`
for every value except `disabled`.

| Value | Behavior |
|-------|----------|
| `disabled` | Authentication is off. No principal is derived and no token is required. |
| `jwtUnverified` | The bearer JWT's payload is decoded to extract the principal id, but the signature, issuer, audience, and expiry are **not** verified. Token validity is delegated to a trusted upstream component (e.g. an Envoy auth extension) that has already verified the token. **Default.** Backed by `auth/auth_tokens/jwt_unverified_decoder.py`. |
| `jwt` | The bearer JWT is verified locally using OpenID discovery. Requires `openid_configuration_uri` and `jwt_audiences`. |
| `opaque` | The bearer token is validated against the OIDC provider's introspection/userinfo path. Requires `openid_configuration_uri`. |
| `userInfoService` | The bearer token is resolved to a principal id by calling a deployed user-info service over REST. Requires `user_info_service_uri`. Backed by `auth/auth_tokens/user_info_service_decoder.py`. |

The default is `jwtUnverified`: the service trusts the upstream component in
front of it to have verified every token. Set `principal_source` to `jwt` to
have the service verify tokens itself, or to `disabled` for a local, tokenless
run.

### Decoders backing these modes

- **No-verify JWT decoder** (`auth/auth_tokens/jwt_unverified_decoder.py`) backs
  the `jwtUnverified` mode. It decodes the JWT payload to read the principal-id
  claim (`principal_id_claim`, default `sub`) and the `exp` claim, performing no
  signature, audience, or expiry verification. It must only be used where a
  trusted upstream component has already validated the token.
- **REST user-info-service client**
  (`auth/auth_tokens/user_info_service_decoder.py`) backs the `userInfoService`
  mode. It forwards the caller's bearer token to
  `GET {user_info_service_uri}/api/v1alpha/users/me`, returns the response `id`
  field as the principal id, and derives a short-lived expiry. It retries on
  transient faults (5xx, 429, transport errors), bounds the response body at
  64 KiB, and scrubs errors so token material, URLs, and response bodies are
  never logged; its exceptions chain no underlying aiohttp exception, whose
  text holds the URL. A `401`/`403` surfaces as an authentication failure; other
  non-2xx responses, an unreachable backend, or a malformed/oversized body
  surface as a server error. The lookup also carries the inbound request's
  [forwarded headers](#header-forwarding) and, with tracing on, W3C trace
  context.

### `user_info_service_uri`

`user_info_service_uri` (env `OMNI_EVENTS_USER_INFO_SERVICE_URI`) is the base
URI of the user-info service. It is consulted only when `principal_source` is
`userInfoService`.

### `permissions_enabled`

`permissions_enabled` (env `OMNI_EVENTS_PERMISSIONS_ENABLED`, default `false`)
gates authorization checks. Permission checks run if and only if this flag is
set; behavior is keyed solely on the explicit flag, not on whether a permissions
endpoint value is configured. Each call to the permission service carries the
caller's token, the request's [forwarded headers](#header-forwarding) and, with
tracing on, W3C trace context.

`repr()` and `str()` of the permission models (`AuthorizationRequest`,
`AuthorizationBatchRequest`, `Resource`, `Principal` and the rest) never show
the token, `Resource.id` or `data`, `Principal.sub` or `info`, a `context` map,
or a response's `reason`, so a model that ends up in a log line leaks none of
them. What is sent to the permission service is unchanged, and so are model
equality and hashing.

> **Breaking rename (6.0.0):** `permissions_enabled` was renamed from
> `authorization_enabled`, and its environment variable changed from
> `OMNI_EVENTS_AUTHORIZATION_ENABLED` to `OMNI_EVENTS_PERMISSIONS_ENABLED`.
> Update any deployments that set the old variable; the old name is no longer
> read.

### Validation rules

`AuthSettings.validate_token_settings` enforces these rules at settings load.
The module-level `auth_settings` singleton is built when
`notification_common.config.auth_settings` is first imported, so a violation
raises `ServerError` at import, which stops the service before it serves
anything:

- `permissions_enabled=true` with `principal_source=disabled` is rejected —
  permissions require authentication.
- `principal_source=jwt` requires both `openid_configuration_uri` and
  `jwt_audiences`.
- `principal_source=opaque` requires `openid_configuration_uri`.
- `principal_source=userInfoService` requires `user_info_service_uri`.
- `jwtUnverified` (the default) and `disabled` impose no additional
  requirements.

`openid_enabled` is an infra-only field and `token_verification_type` is the
OIDC datum distinguishing the `jwt` vs `opaque` decoders; neither independently
gates behavior.

## REST CORS

`NotificationRestServer.create_app` adds Starlette's `CORSMiddleware` only for
an explicit list of browser origins. `cors_allow_origins` (env
`OMNI_EVENTS_CORS_ALLOW_ORIGINS`, on `CommonSettings`) takes a comma-separated
list or a JSON array, for example
`OMNI_EVENTS_CORS_ALLOW_ORIGINS=https://app.example.com,https://admin.example.com`.

- Empty (the default): no CORS middleware is added, so browsers receive no
  `Access-Control-Allow-Origin` header and do not let cross-origin pages read
  the responses.
- A listed origin is echoed back in `Access-Control-Allow-Origin` with
  `Access-Control-Allow-Credentials: true`; any other origin is not.
- Each entry must be written exactly as browsers send the `Origin` header,
  because the middleware compares the two as exact strings: `http` or
  `https`, an ASCII host (give an internationalized domain in punycode, and
  IP addresses in canonical form), and a port only when it is not the
  scheme's default (`:80` for `http`, `:443` for `https`), with no user info,
  wildcard, trailing dot, path, or trailing slash. Entries are trimmed and
  lower-cased, and anything else raises `ServerError` when the settings load.
- `*` and `null` are rejected with `ServerError`: combined with credentials, a
  wildcard would let any web page make credentialed calls, and `null` is the
  origin that sandboxed iframes and `file://` pages send.

`create_app` also accepts a `cors_allow_origins` argument, which overrides the
setting and is checked by the same rules at startup, and `cors_enabled=False`
still turns CORS off whatever origins are configured.

> **Breaking change (7.0.0):** CORS used to answer every origin
> (`allow_origins=["*"]` with credentials) whenever `cors_enabled` was true.
> Deployments whose browser clients call the service's REST API directly
> must now list those origins in `OMNI_EVENTS_CORS_ALLOW_ORIGINS`.

## Discovery CapabilitiesService

`NotificationServer` can serve the v2 Discovery `CapabilitiesService`
(`nvidia.omniverse.discovery.capabilities.v2alpha.CapabilitiesService`) so the
Discovery Kubernetes operator can enumerate your service's APIs. The operator
calls `ListServices`, and the server returns a single, statically-configured
`ServiceEntry` describing your gRPC and REST APIs.

The capabilities service is **opt-in**. A subclass turns it on by overriding
`capabilities_service_entry()` to return a populated `ServiceEntry`; the default
returns `None`, which keeps the service off.

The ergonomic way to build the entry is the `build_capabilities_entry(...)`
convenience classmethod. It auto-derives the `grpc_services` portion of the
`ServiceEntry` from the server's own exposed gRPC service name(s) —
`cls.service_name()`, plus the capabilities service itself when
`grpc_capabilities_enabled` is on — so the override supplies only the discovery
type key (`service_name`) and its REST resources/versions, rather than
hand-listing every gRPC service name:

```python
from nvidia.omniverse.discovery.capabilities.v2alpha import capabilities_pb2

class MyServer(NotificationServer):
    @classmethod
    def capabilities_service_entry(cls) -> capabilities_pb2.ServiceEntry | None:
        return cls.build_capabilities_entry(
            service_name="notification-consumer",  # the discovery type key
            rest_services=[
                # ... describe this service's REST resources/versions ...
            ],
        )
```

`build_capabilities_entry(...)` is optional and additive. Hand-authoring a full
`ServiceEntry` still works, and remains the escape hatch when you need to
advertise gRPC service names beyond this server's own:

```python
class MyServer(NotificationServer):
    @classmethod
    def capabilities_service_entry(cls) -> capabilities_pb2.ServiceEntry | None:
        return capabilities_pb2.ServiceEntry(
            # ... describe this service's gRPC and REST APIs by hand ...
        )
```

When the hook returns an entry and `grpc_capabilities_enabled` is set,
`NotificationServer` registers the `ListServices` RPC, adds the service to
server reflection, and marks it SERVING in the health service. The `ListServices`
RPC is **unauthenticated by design** — so the discovery scan can reach it without
credentials — and, like the health and reflection endpoints, is exempted from
metrics and tracing instrumentation and writes no [access record](#access-logs).

### `grpc_capabilities_enabled`

`grpc_capabilities_enabled` (env `OMNI_EVENTS_GRPC_CAPABILITIES_ENABLED`, default
`true`) is a `CommonSettings` (`common_settings`) flag, alongside
`grpc_health_checking_enabled` and `grpc_reflection_enabled`. The capabilities
service is served only when this flag is on **and** `capabilities_service_entry()`
returns a non-`None` entry; setting the flag to `false` disables the service even
for a subclass that overrides the hook.

## Publishing events

**Delivery mode.** `Publisher` publishes every event non-persistent (AMQP
delivery mode 1). Whether an event survives a broker restart therefore depends
on the queue that holds it: a quorum queue keeps every message whatever its
delivery mode, and a classic queue loses non-persistent messages when the
broker restarts. A dead-lettered copy keeps the event's delivery mode. Declare
as a quorum queue any queue you bind to the `events` exchange, and any
dead-letter queue fed from one, that must keep events across a broker restart.

**Publish results.** A `SuccessfulPublishingResult` from `Publisher.publish` or
`Publisher.batch_publish` means that the `events` exchange accepted the event,
which goes to whichever queues have a binding that matches it at that moment,
possibly none.

A `FailedPublishingResult` for an event that failed with an exception carries
a `reason` of the form
`Failed to publish event: <exception class> - <exception text>`, and the reason
may reach your own API clients. Where the exception's text would hold an object
repr or the broker's address, the reason is instead `Failed to publish event: `
followed by one of these fixed phrases:

- `the broker did not accept the event`: the broker nacked or rejected the
  publish.
- `the channel was closed`.
- `the connection was closed`.
- `the connection to the broker failed`.
- `an AMQP protocol error occurred`.

When `Publisher.batch_publish` cannot get a channel, every event in the batch
fails with a reason that starts `Failed to get channel for batch publish: ` and
continues with the same exception class and text, or the same fixed phrase.

A `Publisher.batch_publish` call made after shutdown has begun fails every
event in the batch with the reason `Service is shutting down`, the one reason
that does not come from an exception. A `Publisher.publish` call made after
shutdown has begun reports it through the exception form, with the exception
class `RabbitmqShutdownError`. A call already publishing when shutdown begins
reports its failures through the exception reasons above: a batch reports each
remaining event that fails with its own reason, such as
`Failed to publish event: the channel was closed`, or, if its channel request
fails, every event with the `Failed to get channel for batch publish: ` form.

## Observability

The settings below are on `CommonSettings` (`common_settings`) unless noted, and
their environment variables carry the `OMNI_EVENTS_` prefix.

### Logging

`start_servers` and `run_autoscaler` configure logging for you. Every log
record goes to the process's stdout; collect logs from the container's stdout.
Logs are never exported over OTLP, whatever the tracing and metrics settings.

> **Removed setting:** `OMNI_EVENTS_OTLP_LOGS_ENDPOINT` is no longer read. A
> deployment that still sets it starts normally and the value is ignored, so
> charts can drop it.

**Format.** `structured_logging` (env `OMNI_EVENTS_STRUCTURED_LOGGING`, default
`false`) selects the record format.

- Off: each record is text, `<time> - <LEVEL>:<logger>:<message>`, for
  example `2026-11-10 19:24:50,806 - INFO:app.main:Server started`. A record's
  traceback follows on the next lines, and a newline in a message is written
  as is, so a text record can span several lines.
- On: each record is one JSON object on one line, with the keys `timestamp`
  (ISO-8601 UTC with millisecond precision, such as
  `2026-11-10T19:24:50.806Z`), `level`, `logger`, `message` and
  `service.name`, plus `exception` (the formatted traceback) when the record
  carries exception information and `stack` when it carries stack
  information. Newlines in a message or traceback are escaped, so a record
  never spans more than one line.

  ```json
  {"timestamp": "2026-11-10T19:24:50.806Z", "level": "INFO", "logger": "app.main", "message": "Server started", "service.name": "my-service"}
  ```

`service.name` is the same value the service reports as the OpenTelemetry
resource `service.name`: `OMNI_EVENTS_SERVICE_NAME` when it is set, and
otherwise the `name` in the service's `pyproject.toml` (see
[Telemetry settings](#telemetry-settings)).

**Exception text.** An exception's text can quote a request value, a backend
response or a URL, so these records never carry it: the record of an exception
that a gRPC call or a REST request raised, the authentication decoders'
failure and retry records, uvicorn's `Exception in ASGI application` record,
and the record of an exception that no code handled on the event loop. In
place of the text, each names the exception's description (or, for an HTTP
error, its status):

- its class;
- for a library domain error (`NotificationBaseException` and its subclasses,
  or `PermissionClientError`), also its message, including any
  `internal_message`;
- for a pydantic validation failure, also its locations and error types, and
  for an aiohttp HTTP error, also its status.

The traceback (the `exception` key, or the lines after a text record) keeps
every frame, with each exception's description in place of its text. A gRPC
handler's `context.abort`, like the library's authentication refusal, is not
an error: it is logged at DEBUG with the method and the status code only,
without a traceback, and with access logs on, the call's
[access record](#access-logs) shows how it ended.

`start_servers` installs the event-loop handler only while the loop has none
of its own, so a handler your service sets is kept.

In your service:

- Put diagnostics in a domain error's `internal_message`, which is logged but
  never sent to the client, and keep both of its messages within the rule
  under **Identities and payloads** in [Access logs](#access-logs).
- In your own logs and spans, render an exception through
  `notification_common.observability.safe_exceptions`:
  `describe_exception(exc)` for a message,
  `log_exception(logger, level, msg, *args, exc=exc)` for a record with the
  traceback as above, and `record_exception(span, exc)` for a span.

**Trace correlation.** With tracing on (`OMNI_EVENTS_TRACING_ENABLED`, which
falls back to `OMNI_EVENTS_TELEMETRY_ENABLED` when unset), the service's log
records carry the ids of the active span:

- A text record starts with
  `[trace_id=<32 hex digits> span_id=<16 hex digits>]`. A record logged
  outside a span shows `[trace_id=0 span_id=0]`.
- JSON records carry `trace_id` and `span_id` keys, with the same hex values, for
  records logged inside a span. A record logged outside a span has neither key.

With tracing off, no record carries trace fields. The autoscaler sets up no
tracing, so its records never carry trace fields in either format, whatever
`OMNI_EVENTS_TRACING_ENABLED` and `OMNI_EVENTS_TELEMETRY_ENABLED` say.

**Levels.** The service logs at `log_level` (env `OMNI_EVENTS_LOG_LEVEL`,
default `INFO`); the autoscaler logs at its own `scaler_log_level`, which is on
`scaler_settings`, not `common_settings` (env `OMNI_EVENTS_SCALER_LOG_LEVEL`,
default `INFO`). Level names are
case-insensitive. The `aio_pika` and `aiormq` loggers emit WARNING and above
only. Levels do not apply to [access records](#access-logs), which are written
whatever any level says.

**Autoscaler.** The autoscaler reads `OMNI_EVENTS_STRUCTURED_LOGGING` and
`OMNI_EVENTS_SERVICE_NAME` too. A chart that turns on structured logging must
set the variable in the autoscaler Deployment's environment as well as the
service's, and a chart that sets the service name must set it there too if the
autoscaler's JSON lines should carry the same `service.name`. The autoscaler
loads the same `common_settings`, so an invalid value in its environment, such
as an out-of-range `OMNI_EVENTS_TRACE_SAMPLING_RATIO`, an
`OMNI_EVENTS_ACCESS_LOG_HEADERS` that is not a JSON object of strings, or an
`OMNI_EVENTS_FORWARD_HEADERS` entry that is not a header name, stops it at
startup even though it does no tracing, serves no API and forwards no header.
The access-log [operation filter](#operation-filter) lists are the exception:
loading the settings never checks them, so they never stop the autoscaler.

### Access logs

API access logs record each business REST request and gRPC call the service
serves, as the platform's API access-log specification requires: which
operation was called, its identifying parameters, and how it ended. They are
off by default.

**Settings.** Map the platform's chart keys to these variables in the
service's chart; the variables keep the `OMNI_EVENTS_` prefix:

| Setting | Env | Default | Platform chart key |
|---------|-----|---------|--------------------|
| `access_log_enabled` | `OMNI_EVENTS_ACCESS_LOG_ENABLED` | `false` | `observability.logging.access.enabled` |
| `access_log_headers` | `OMNI_EVENTS_ACCESS_LOG_HEADERS` | `{}` | `observability.logging.access.headers` |
| `access_log_include_operations` | `OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS` | empty | `observability.logging.access.operations.include` |
| `access_log_exclude_operations` | `OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS` | empty | `observability.logging.access.operations.exclude` |

- `access_log_enabled` is the only switch. On, the gRPC server and the REST app
  write access records whatever `OMNI_EVENTS_LOG_LEVEL`, any logger's level and
  `OMNI_EVENTS_STRUCTURED_LOGGING` say. Off, they write none.
- `access_log_headers` is a JSON object that maps a record field to a request
  header, for example `{"ip": "x-forwarded-for", "ua": "user-agent"}`; see
  [Header fields](#header-fields).
- `access_log_include_operations` and `access_log_exclude_operations` are the
  operation filter, which narrows the records to selected operations; see
  [Operation filter](#operation-filter). Set at most one of them.

**Records.** Each access record is one JSON line on stdout, in both log
formats, shaped `{"type": "access", "access": {...}}`. The library's
operational JSON log records never carry a top-level `type` key, so a pipeline
can pick out access records on `type` alone. Access records carry no timestamp
or `service.name` of their own: the container runtime and the log pipeline
(Loki) timestamp each line, so raw stdout shows access lines without either.

The fields under `access`, in this order:

- `transport`: `"REST"` or `"gRPC"`, which tells you how to read
  `response.status`.
- The [header fields](#header-fields), when the header map names any.
- `operation`: the name of the type of request (see
  [Service hooks](#service-hooks)). It is on every record of a call that
  matched a business route or method, including a call refused before its
  handler ran, and is omitted for an unknown route or method.
- `endpoint`: for REST, `{METHOD} {route template}` including any
  `include_router` prefix (for example `GET /api/v1/events/{eid}`), or the raw
  `{METHOD} {path}` when no route matched; never the query string. For gRPC,
  the full method path.
- `request`: `params`, plus `index` on each item record of an
  [unwound](#unwinding) call (0-based, in request order), `index: 0` on a
  stream's opening record, and the message's position in the inbound stream on
  a request-message record.
- `response`: `status` (the HTTP status code, or the numeric gRPC status code),
  `final: true` on a stream's closing record, and `detail` when there is
  something to add. A gRPC `detail` always has `code`, the status name, and on
  an error `message`, the status message in readable (not percent-encoded)
  form. When `ExceptionInterceptor` turned an exception a handler raised into
  the call's status, `status` and `code` are always the ones the client
  receives, and so is `message`, with one exception: for a pydantic
  `ValidationError`, or a `ValueError` or `PermissionError` that is not a
  library domain error, `message` is the exception's description (its class,
  or a validation failure's locations and error types), not the text the
  client received, which can quote request content. A REST `detail` never
  comes from a response body. A REST call-level record, and a combined record
  with a status of `400` or more, has a `message` when the request recorded
  one; see [REST error messages](#rest-error-messages). On both transports, a
  successful request/response call's combined records also carry the `detail`
  keys its handler set with
  [`set_response_detail`](#adding-to-a-calls-records), after gRPC's `code`.

The library adds no principal field, trace or span ids, or whole request or
response body to a record. By default, a REST record carries the path and
query parameters the route declares and no others, so redact any declared
parameter that holds a secret (see [Service hooks](#service-hooks)). A params
extractor may select fields from a gRPC request message or a REST request
body.

**Identities and payloads.** One rule covers every value a service or operator
puts into a record:

- the request headers the header map copies (see
  [Header fields](#header-fields));
- the path and query parameters a route declares;
- what a params extractor returns;
- the `params` passed to
  [`record_request_message`](#adding-to-a-calls-records);
- the `detail` passed to [`set_response_detail`](#adding-to-a-calls-records);
- the `message` passed to [`record_rejection`](#recording-a-rejection);
- the details of a gRPC handler's own `context.abort` or of a
  `GrpcException`;
- the `str` `detail` of an `HTTPException` that a REST handler or dependency
  raises;
- a library domain error's client message.

The last four become `response.detail.message` verbatim. Such a value may
hold an opaque identity-provider user ID (`sub` or object id), but never a
name, an email address, a display name, profile data, a token or other
credential, or an event payload. A storage path that names a user, such as
`/users/<name>/…`, counts as a name: remove a declared parameter that carries
one with `redacted_params`, or give the operation an extractor that leaves it
out (see [Service hooks](#service-hooks)).

An `HTTPException`'s `str` `detail` is recorded as it is, with no telemetry
copy in its place, so code that raises one, a dependency included, must keep
personal data out of it, as a domain error's messages must.

**Record shapes.** One example of each:

- **Combined**: a call whose handler ran, success or failure.

  ```json
  {"type": "access", "access": {"transport": "REST", "operation": "get_event", "endpoint": "GET /api/v1/events/{eid}", "request": {"params": {"eid": "42"}}, "response": {"status": 200}}}
  ```

- **Item**: the combined records of an [unwound](#unwinding) call, one per
  item, each with its `request.index` and the call's `response.status`. Here
  the handler reported each item's own outcome with
  [`set_response_detail`](#adding-to-a-calls-records).

  ```json
  {"type": "access", "access": {"transport": "gRPC", "operation": "batch_publish_events", "endpoint": "/example.v1.EventService/BatchPublishEvents", "request": {"index": 0, "params": {"event_type": "build.started"}}, "response": {"status": 0, "detail": {"code": "OK", "success": true}}}}
  {"type": "access", "access": {"transport": "gRPC", "operation": "batch_publish_events", "endpoint": "/example.v1.EventService/BatchPublishEvents", "request": {"index": 1, "params": {"event_type": "build.finished"}}, "response": {"status": 0, "detail": {"code": "OK", "success": false}}}}
  ```

- **Call-level**: a call refused before its handler ran; it has no `request`.

  ```json
  {"type": "access", "access": {"transport": "gRPC", "operation": "publish_event", "endpoint": "/example.v1.EventService/PublishEvent", "response": {"status": 16, "detail": {"code": "UNAUTHENTICATED", "message": "No authentication token provided"}}}}
  ```

- **Unknown**: a call-level record for a route or method the service does not
  serve, with no `operation` and the requested `endpoint`.

  ```json
  {"type": "access", "access": {"transport": "gRPC", "endpoint": "/example.v1.EventService/Missing", "response": {"status": 12, "detail": {"code": "UNIMPLEMENTED"}}}}
  ```

- **Opening**: the start of a stream, with no `response`.

  ```json
  {"type": "access", "access": {"transport": "REST", "operation": "stream_events", "endpoint": "GET /api/v1/events/stream", "request": {"index": 0, "params": {"topic": "builds"}}}}
  ```

- **Request message**: a later request message of a gRPC client- or
  bidirectional-streaming call, written only when its handler calls
  [`record_request_message`](#adding-to-a-calls-records), with no `response`.
  `index` is the message's position in the inbound stream, so messages that
  were not recorded show as gaps.

  ```json
  {"type": "access", "access": {"transport": "gRPC", "operation": "manage_dead_lettered_events", "endpoint": "/example.v1.EventService/ManageDeadLetteredEvents", "request": {"index": 3, "params": {"action": "REPLAY", "event_count": 2}}}}
  ```

- **Closing**: how a stream ended, with no `request`.

  ```json
  {"type": "access", "access": {"transport": "REST", "operation": "stream_events", "endpoint": "GET /api/v1/events/stream", "response": {"final": true, "status": 200}}}
  ```

**Which calls produce records.** Every call except the
[excluded](#exclusions) ones, the ones the [operation
filter](#operation-filter) drops, and exactly two gRPC cases, which write no
record and no metric:

- a unary-unary or server-streaming call whose request message the gRPC core
  rejects for its size (`RESOURCE_EXHAUSTED`);
- a unary-unary or server-streaming call the client cancels before its request
  message arrives.

In both, the gRPC runtime ends the call before the request deserializer or the
handler runs, so the library has nothing to record. An oversized request
message on a client- or bidirectional-streaming call is different: the handler
is already running, so the call ends with its closing record, but that record
carries `0` (`OK`) while the client receives `8` (`RESOURCE_EXHAUSTED`). The
handler sees its request stream end normally, and the gRPC runtime gives the
server no sign of the rejection, so this is a limit of the gRPC runtime, not a
choice of the library.

- A call whose handler ran writes one combined record, or one per item when
  its operation [unwinds](#unwinding), including on a handler error (a `500`,
  a `422` the handler raised, a gRPC status the handler aborted with).
- A call refused before its handler writes one call-level record with its
  `operation`: an authentication failure (`401` / `UNAUTHENTICATED`), a FastAPI
  request-validation failure (`422`), a refusal by any middleware the service
  adds (a `413` for an oversized body, for example), and a `500` from a
  middleware that raised. An authentication failure's record carries the
  message the client receives as `detail.message`, on both transports.
- A request for an unknown route or method writes one call-level record with
  no `operation`: a REST `404` or `405`, any other REST request that no route
  fully matches (a trailing-slash redirect, or a CORS preflight that the CORS
  middleware answers), and a gRPC `12` (`UNIMPLEMENTED`). A REST `404` or
  `405` record carries no `detail.message`, like the gRPC one; a REST request
  for an unknown route that fails authentication records its `401` with the
  message, as above.
- A gRPC unary-unary or server-streaming call whose request message fails to
  decode writes one call-level record with its `operation` and the status the
  client receives, for example `"response": {"status": 2, "detail": {"code":
  "UNKNOWN", "message": "Could not deserialize the request: DecodeError"}}`.
  The message names the error's class only, never the request's bytes. A client- or
  bidirectional-streaming call whose request message fails to decode ends
  with its closing record, carrying the status the client receives (`13`,
  `INTERNAL`).
- A stream writes one opening and one closing record. Between them, a gRPC
  client- or bidirectional-streaming call writes one request-message record
  for each message its handler records with
  [`record_request_message`](#adding-to-a-calls-records), and none for the
  others; the library never writes one on its own, and no stream writes a
  record per response message.
  Streams are gRPC client-, server- and bidirectional-streaming calls, and REST
  responses whose `content-type` is `text/event-stream`. Any other streamed
  REST body (a `StreamingResponse` of another media type) is not a stream
  here: it writes its combined record, or its item records, when it ends.
  - The opening record carries `request.params`. REST writes it when the
    response starts; gRPC writes it when a server-streaming handler starts,
    and when a client- or bidirectional-streaming handler reads its first
    request message. A gRPC handler that ends before reading a message, or
    that reads with `context.read()`, writes the closing record only.
  - The closing record is written however the stream ends: normally, on an
    error, when the client cancels or disconnects, and when the server shuts
    down. It is lost only when the process is killed without a shutdown, as
    when it outlives the pod's termination grace period.
  - A stream refused before its handler (an authentication failure, for
    example) writes one call-level record and no closing record. A REST
    event-stream route whose handler answers with anything other than an event
    stream (an error, for example) is recorded like any other call whose
    handler ran.

**Status.**

- REST: `response.status` is the status the app started its response with,
  even when sending that response then fails. When no response started, it is
  the status passed to `record_rejection`, if a service layer called it;
  otherwise `500` when an error (an `Exception`, not a cancellation) escaped;
  otherwise `499` (the conventional "client closed request" code), meaning the
  request was cancelled before any response started. Under uvicorn, a client
  that leaves before the response starts does not cancel the request, so it is
  recorded with the status the app went on to send. A closing record keeps the
  status its stream started with, so a server-sent-event stream the client
  disconnects from closes with `200`.
- gRPC: `response.status` is the status the client receives: one a handler or
  interceptor set or aborted with, including the status `ExceptionInterceptor`
  maps a raised exception to (whose `detail.message` can differ from the
  client's; see `response` above), or the gRPC runtime's `2` (`UNKNOWN`) for a
  unary request that fails to decode; otherwise `0` (`OK`). A call the client
  cancels, a call the server stops at shutdown, and a response stream closed
  early record `1` (`CANCELLED`). One exception: a client- or
  bidirectional-streaming call whose request message the gRPC core rejects for
  its size closes with `0` (`OK`), while the client receives `8`
  (`RESOURCE_EXHAUSTED`); see [Which calls produce records](#access-logs).

#### Exclusions

Infrastructure and discovery calls never write a record, even when they fail.
The defaults are in `notification_common.config.observability_config`:

- `ACCESS_LOG_EXCLUDED_PATHS`: `/api/v1/health`, `/api/v1beta/health`,
  `/docs`, `/docs/oauth2-redirect`, `/openapi.json`, `/redoc`, and
  `/v1beta/services`, the REST discovery probe, which discovery sends to a
  service that has no gRPC port.
- `ACCESS_LOG_EXCLUDED_METHODS`: the gRPC health `Check`, `List` and `Watch`
  methods, and server reflection (`grpc.reflection.v1alpha` and
  `grpc.reflection.v1`).
- `ACCESS_LOG_EXCLUDED_METHOD_PREFIXES`: `/nvidia.omniverse.discovery.capabilities.`,
  so every method of the Discovery capabilities package is excluded, in every
  version (`v2alpha`, `v2beta` and any later one).

A method is excluded whether or not the server serves it, so a probe the
server answers with `12` (`UNIMPLEMENTED`) writes no unknown-method record
either. The discovery operator, for example, probes `v2beta`
`CapabilitiesService/ListServices` before the `v2alpha` one the library
serves, and `Health/List` and `grpc.reflection.v1` are defined by their
protocols but not served.

These lists are separate from the tracing exclusions and from the gRPC
authentication exemptions: `create_app(tracing_excluded_paths=...)` does not
change them, and they change neither. A service excludes further non-business
paths and methods through `excluded_paths` and `excluded_methods` in its
[hooks](#service-hooks), which add to the defaults rather than replace them.

Matching is exact. A REST path is excluded only when an entry, a default or
the service's own, equals the request's full path, without the query string,
and a gRPC method only when an entry equals its full method path. The one
exception is `ACCESS_LOG_EXCLUDED_METHOD_PREFIXES`, whose entries match by
prefix. So list each path under every API version that serves it, for example
both `/api/v1/metrics/channel-pool` and `/api/v1beta/metrics/channel-pool`.

#### Operation filter

An operator narrows the access log to the operations they need with one of
two lists of operation names, the reported names that records carry in
`operation` (see [Service hooks](#service-hooks)):

- `OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS`: only the calls of the
  operations it names are logged.
- `OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS`: every call except those of the
  operations it names is logged.
- Both empty, the default: every call is logged.

Each is a comma-separated list, for example
`OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS=get_event,list_events`; JSON is not
accepted. Whitespace around an entry is ignored and empty and repeated entries
are dropped, so an empty or blank variable is an empty list.

- An entry matches a call only when it equals the call's `operation` exactly,
  letter case included.
- A call with no `operation`, a request for an unknown route or method, is
  always logged, whatever the lists say.
- A call is logged completely or not at all, decided once when it starts. A
  dropped call writes no record of any shape: not its call-level record when it
  is refused before its handler (a `401`, a `413` or a `422`, for example),
  none of its item records, and none of a stream's opening, request-message and
  closing records. The library copies no REST request body for a dropped call
  and never runs its extractor.
- The filter only removes records: an [excluded](#exclusions) call is never
  logged, whatever the lists say.

**Startup check.** While access logs are on, `start_servers` checks the lists
once logging is configured and before it connects to RabbitMQ or starts a
server. It refuses to start, logging one ERROR `Refusing to start: <message>`
and raising `ValueError` with the message, when:

- both lists are set: `OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS and
  OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS are both set; set at most one of
  them`;
- the set list names an operation that no server's hooks list in
  [`published_operations`](#service-hooks):
  `OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS names operations this service does
  not publish: 'get_evnt'. Published operations: get_event, list_events,
  publish_event`. Every unknown entry is quoted, in the list's order, and the
  published names are sorted. A health or discovery endpoint has no operation,
  so naming one is refused the same way. When the hooks publish nothing, the
  message ends `Published operations: none (the service's
  AccessLogHooks.published_operations is empty)`, so **a service whose
  operators may set a list must fill `published_operations`**.

While access logs are off, the lists are neither checked nor applied. Loading
the settings never checks them, so they cannot stop the autoscaler, which
loads the same settings.

`check_operation_filter(*hooks)`, from `notification_common.access_log`, is
that startup check. It reads `common_settings`, takes what each server's
`access_log_hooks()` returns (`None` publishes nothing), and raises as above.
The library cannot list the operations a server serves, so test that your
`published_operations` names every one of them, and use
`check_operation_filter` to test that your service refuses a bad list:

```python
import pytest

from notification_common.access_log import check_operation_filter
from notification_common.config.common_settings import common_settings


def test_refuses_an_unpublished_operation(mocker):
    mocker.patch.object(common_settings, "access_log_enabled", True)
    mocker.patch.object(
        common_settings, "access_log_include_operations", ["publish_evnt"]
    )

    with pytest.raises(ValueError, match="'publish_evnt'"):
        check_operation_filter(
            MyServer.access_log_hooks(), MyRestServer.access_log_hooks()
        )
```

Both transports read the lists from `common_settings` on every call, so a
test can patch either list at any time; a call that has started keeps the
decision it was made with.

#### Header fields

`OMNI_EVENTS_ACCESS_LOG_HEADERS` copies request headers onto every record of a
call:

- Each key is a field under `access`, and each value names a request header,
  matched case-insensitively, gRPC metadata keys included.
- A header that is absent, empty, or longer than 1024 characters as written
  (`ACCESS_LOG_MAX_HEADER_FIELD_LENGTH`, in
  `notification_common.access_log.headers`) omits its field. When a header
  appears more than once, its first value is copied.
- The length counts the value as the record writes it, JSON-escaped: a
  non-ASCII character counts 6 or 12, and a newline 2. A longer value is
  never truncated; its field is left out, and the call's other mapped headers
  are copied as usual. The first omission for each header logs one WARNING
  per process that names the header and the value's written length, never
  the value. The bound stops one long header from pushing a record past the
  16 KiB line length at which the container runtime splits a stdout line,
  which some log collectors fail to rejoin, breaking the record's JSON. It
  bounds each field, not their number: each mapped header can add up to about
  1 KiB, as written, to every record of a call, so keep the mapped headers
  together with what your params add well under 16 KiB.
- A gRPC binary (`-bin`) metadata value is recorded in its base64 wire form.
- An entry whose field is `transport`, `operation`, `endpoint`, `request` or
  `response`, or whose header is `authorization`, `proxy-authorization`,
  `cookie` or `set-cookie` (in any case), is dropped with one startup WARNING
  that names the field and the header, so those four headers are never
  copied. The library drops no other header, so map only headers whose values
  meet **Identities and payloads** in [Access logs](#access-logs); never map
  an API-key header, for example.
- An empty or whitespace-only value counts as `{}`. Any other value that is not
  a JSON object of strings is rejected when the settings load, which stops the
  service, and the autoscaler too (see [Logging](#logging)).

To correlate the records of a call with an upstream request, map a gateway
correlation header such as `x-request-id`; records carry no request id or trace
id of their own.

#### uvicorn's access log

While access logs are on, the REST server turns uvicorn's own text access log
(the `uvicorn.access` logger) off. While they are off, uvicorn's line is
unchanged. A filter a service installs on `uvicorn.access`, for example one
that redacts a token from the query string, therefore matters only while
access logs are off; with them on, redact through `redacted_params` instead.

#### Service hooks

A service configures its access log with one `AccessLogHooks` object from
`notification_common.access_log`, returned from the `access_log_hooks()`
classmethod (defined on `ServerBase`) of **both** its `NotificationServer`
subclass and its `NotificationRestServer` subclass, so both transports rename,
extract, redact, unwind and exclude alike. The default `access_log_hooks()` returns
`None`, which means the library defaults. Each server reads it once, when it is
built, and `start_servers` reads both at startup for the [operation
filter](#operation-filter)'s check.

| Field | Type | Effect |
|-------|------|--------|
| `operation_names` | `Mapping[str, str]` | Renames a default operation name (see below) on both transports: the key is the default name and the value the name to report. |
| `params_extractors` | `Mapping[str, ParamsExtractor]` | Replaces an operation's default `request.params`. Keyed by the reported (renamed) operation name. |
| `redacted_params` | `Collection[str]` | Top-level keys removed from every record's `request.params` on both transports, after any extractor ran. |
| `excluded_paths` | `Collection[str]` | REST paths that write no record, in addition to `ACCESS_LOG_EXCLUDED_PATHS`. Each entry must equal the full request path, as [Exclusions](#exclusions) describes. |
| `excluded_methods` | `Collection[str]` | Full gRPC method paths (`/package.Service/Method`) that write no record, in addition to `ACCESS_LOG_EXCLUDED_METHODS` and `ACCESS_LOG_EXCLUDED_METHOD_PREFIXES`. Matched exactly. |
| `item_limits` | `Mapping[str, int]` | The most item records one call of an operation writes when its extractor returns a sequence: the operation's own item cap, such as the largest batch it accepts. Keyed by the reported operation name, and required for an operation that [unwinds](#unwinding). |
| `published_operations` | `Collection[str]` | The service's complete set of reported operation names, on both transports: the names an operator may list in the [operation filter](#operation-filter), checked at startup against the union of both servers' sets. Empty, the default, publishes nothing, so while access logs are on, any filter list refuses to start. When it is not empty, every `operation_names` value and every `params_extractors` and `item_limits` key must be in it, which catches a misspelled name when the hooks are created. Health and discovery endpoints have no operation and never belong here. |

Every field is optional and keyword-only. The fields are copied into immutable
containers when the object is created, so changing an argument afterwards has
no effect. `AccessLogHooks(...)` raises:

- `TypeError` when a mapping field is not a mapping; when a collection field
  is a bare `str` or `bytes`, which would iterate as characters, or holds
  anything but strings; when an `operation_names` key or value is not a `str`;
  when an extractor is not callable; or when `item_limits` maps anything but a
  `str` to an `int` (a `bool` is refused);
- `ValueError` when an `operation_names` key or value is empty, when an
  `item_limits` value is below `1`, when an `item_limits` key names an
  operation that has no params extractor, when a `published_operations` name
  is empty, contains a comma (the filter lists are comma-separated) or has
  leading or trailing whitespace, or when a non-empty `published_operations`
  lacks a name that `operation_names`, `params_extractors` or `item_limits`
  uses.

An `access_log_hooks()` that returns anything other than an `AccessLogHooks` or
`None` raises `TypeError` when the server is built, or earlier, at the
startup check, while access logs are on and exactly one filter list is set.

**Operation names.** By default, a gRPC method reports the snake_case of its
method name (`PublishEvent` gives `publish_event`, and `GetHTTPStatus` gives
`get_http_status`), and a REST route reports its `operation_id`, then its
`name` (by default the endpoint function's name). FastAPI's generated unique id
is never used, because it carries the route's path and so the API version.
Rename through `operation_names` so a REST route and a gRPC method that serve
the same type of request report the same name.

**Params.** By default, a REST record's `request.params` holds the path and
query parameters the route declares (including those a sub-dependency
declares) that the request carries, keyed by their names on the wire: a query
parameter given once is a string and one repeated is a list. Undeclared query
keys, headers, cookies and the body never enter the default params. A gRPC
record's default `request.params` is `{}`.

A `ParamsExtractor` is a function that takes a `ParamsInput` and returns either
a mapping of JSON-serializable values (any other value is written with `str`)
or a sequence of such mappings, which [unwinds](#unwinding) the call. It is
called synchronously, once per call whose records carry `request.params`.
`ParamsInput` has these fields, and fields added later will carry defaults, so
read them by name:

- `transport`: `"REST"` or `"gRPC"`;
- `operation`: the reported operation name;
- `default_params`: what the record would carry without the extractor;
- `message`: for gRPC, the request message of a unary-request call or the
  first request message of a client- or bidirectional-streaming call; `None`
  for REST;
- `body`: for REST, the request body bytes as the app read them (`b""` when it
  read none); `None` for gRPC.

The library never writes a whole body or message into a record: only what the
extractor returns reaches one. It copies a REST request body only while access
logs are on and only for an operation that has an extractor. It keeps that
copy until the extractor has run, so such a request holds roughly twice its
body in memory, and an extractor that parses the body parses it a second time.
A request refused before its handler never runs its extractor, so the library
drops its copy, and copies no more of that body, as soon as
[`record_rejection`](#recording-a-rejection) is called for it or a response
starts before the handler ran. A layer that reads the rest of a refused body
only to discard it therefore costs no second copy from that point on.

What an extractor returns is written to the access records, so it must meet
**Identities and payloads** in [Access logs](#access-logs).

An extractor that raises, or whose return is refused (anything but a mapping,
or a sequence that [Unwinding](#unwinding) refuses), makes the record carry
`params: {}` and logs one WARNING that names the operation and, where there is
one, the exception's class or the refused type, never a value. It never fails
the call.

**Measuring what you add.** To bound what an extractor or
[`set_response_detail`](#adding-to-a-calls-records) adds to a record, measure
each string with `written_length(value: str) -> int`, from
`notification_common.access_log`. It returns the length the value takes in a
written record: `len(json.dumps(value, <the record writer's settings>)) - 2`,
the value's JSON string without its two quotes, with every escape counted in
full, so a non-ASCII character counts 6 or 12 and a newline 2. It uses the
writer's own settings, so your bound keeps counting exactly what is written
if those settings ever change, which a bare `json.dumps` of your own would
not. It measures a `str` only and raises `TypeError` for anything else, so
call it on a value already known to be a `str` (see above).

```python
from notification_common.access_log import AccessLogHooks, ParamsInput
from notification_common.grpc.notification_server import NotificationServer
from notification_common.rest.notification_rest_server import (
    NotificationRestServer,
)


def _publish_params(call: ParamsInput) -> dict[str, str]:
    if call.message is None:  # REST: keep the declared path and query params.
        return dict(call.default_params)
    return {"event_type": call.message.event_type}


ACCESS_LOG_HOOKS = AccessLogHooks(
    # The REST route's function is post_event; report it as the gRPC name.
    operation_names={"post_event": "publish_event"},
    params_extractors={"publish_event": _publish_params},
    redacted_params={"reconnect_token"},
    excluded_paths={
        "/api/v1/metrics/channel-pool",
        "/api/v1beta/metrics/channel-pool",
    },
    # Every operation both servers report, for the operation filter.
    published_operations={"publish_event", "get_event", "list_events"},
)


class MyServer(NotificationServer):
    @classmethod
    def access_log_hooks(cls) -> AccessLogHooks:
        return ACCESS_LOG_HOOKS


class MyRestServer(NotificationRestServer):
    @classmethod
    def access_log_hooks(cls) -> AccessLogHooks:
        return ACCESS_LOG_HOOKS
```

#### Unwinding

An operation that covers a list, such as a batch publish, writes one combined
record per item when its extractor returns a sequence of mappings (a `list` or
`tuple`; a `str`, `bytes`, `bytearray` or `memoryview` never unwinds) and
`item_limits` has an entry for it:

- Each item record carries `request.index`, from `0` in the sequence's order,
  even when there is only one item, and that item's params, with
  `redacted_params` removed from each.
- `operation`, `endpoint`, the header fields and `response.status` are the
  same on every item record of a call. Only `response.detail` can differ: when
  the call succeeds, the handler can give each item its own outcome (one
  event's publish result in a batch, for example) with
  [`set_response_detail`](#adding-to-a-calls-records). A whole-call failure
  writes every item record, each with the same error `response`.
- Only the first `item_limits` items of the sequence are read, no further, and
  each gets one record.
- An empty sequence writes one record with `params: {}` and no `index`. To
  record call-level params for an empty list, return a mapping instead.
- With no `item_limits` entry for the operation, or when any item read is not
  a mapping, the call writes one record with `params: {}` and logs a WARNING.
- Only request/response calls unwind: a gRPC unary-unary call, and a REST call
  whose response is not `text/event-stream`. A sequence returned for a stream
  makes its opening record carry `params: {}`, with a WARNING.
- A call refused before its handler (an authentication failure, a
  request-validation `422`, or a `413` from a service layer, for example)
  writes one call-level record, and the extractor is not called.

```python
import json

from notification_common.access_log import AccessLogHooks, ParamsInput

MAX_BATCH_EVENTS = 100  # The largest batch the operation accepts.


def _batch_params(call: ParamsInput) -> list[dict[str, str]]:
    if call.message is not None:  # gRPC: a BatchPublishEventsRequest.
        return [{"event_type": event.event_type} for event in call.message.events]
    events = json.loads(call.body)["events"]  # REST: {"events": [...]}
    return [{"event_type": event["event_type"]} for event in events]


# The REST route's operation_id is batch_publish_events too. Return this from
# access_log_hooks() on both server classes, as above.
ACCESS_LOG_HOOKS = AccessLogHooks(
    params_extractors={"batch_publish_events": _batch_params},
    item_limits={"batch_publish_events": MAX_BATCH_EVENTS},
)
```

#### Adding to a call's records

A handler adds to its own call's records with two functions from
`notification_common.access_log`. Neither takes a request or context
argument: the library finds the call through the request's context, so they
work in the handler and wherever that context reaches, the same places the
forwarded headers do (see **Tasks and threads** under
[Header forwarding](#header-forwarding)): the tasks the handler starts, a REST
dependency, and a REST route written as a plain function. Both do nothing,
silently, while access logs are off, outside a call, for an
[excluded](#exclusions) call and for a call the
[operation filter](#operation-filter) drops. Neither ever raises: an argument
they refuse logs one WARNING that names the operation and the refused type,
never a value. What you pass is written to the records, so it must meet
**Identities and payloads** in [Access logs](#access-logs).

**`set_response_detail(detail)`** adds your own keys to `response.detail` of
a request/response call: a gRPC unary-unary call, or a REST response that is
not `text/event-stream`.

- A mapping goes on every combined record of the call: its one record, or
  each item record of an [unwound](#unwinding) call.
- A sequence of mappings (a `list` or `tuple`) gives each item its own
  detail: element *i* goes on item record *i*, so build it in the order your
  extractor returned the items. Item records past the end of the sequence get
  none, and elements past the last item record are ignored; neither logs a
  WARNING. An empty sequence is no detail and never logs a WARNING, so an
  empty batch, which writes one record without an index, needs no special
  case. A non-empty sequence on a call that did not unwind is ignored, with
  one WARNING when the records are written, because for REST unwinding is
  decided only then. A call that failed logs no such WARNING, because its
  detail is never considered.
- It applies only when the call succeeds, with gRPC `0` (`OK`) or a REST
  status below `400`. On any other status, every record carries the call's
  error `response` unchanged.
- gRPC's `code` comes first and wins on a clash; your keys follow, in their
  own order. A successful REST record's `detail` holds only your keys.
- Top-level keys must be `str`. The argument is copied when you call the
  function, so changing it afterwards has no effect, and a later call replaces
  an earlier one.
- It does nothing, silently, on any stream, and once the call's records are
  written. On REST, whether a response is a stream is known only when its
  records are written, so an invalid argument from a `text/event-stream`
  handler is still refused with its WARNING; on gRPC a stream ignores any
  argument silently.

```python
from notification_common.access_log import set_response_detail


class EventServicer(EventServiceServicer):
    async def BatchPublishEvents(self, request, context):
        results = await publisher.batch_publish(_events(request))
        # One mapping per event, in the order _batch_params unwound them.
        set_response_detail([{"success": result.success} for result in results])
        return _batch_response(results)

    async def PublishEvent(self, request, context):
        result = await publisher.publish(_event(request))
        set_response_detail({"success": result.success})  # Its one record.
        return _response(result)
```

**`record_request_message(params)`** writes a
[request-message](#access-logs) record for the message a gRPC client- or
bidirectional-streaming handler last received. Call it after the handler
received the message from its request iterator, and before it pulls the
next one, for each message you want recorded.

- The record is written at once, before the stream's closing record. It
  carries `request.index`, the message's 0-based position in the inbound
  stream, and `request.params`, your `params` with `redacted_params` removed,
  and has no `response`.
- Message `0` is the stream's opening record, whose params come from the
  operation's `params_extractors` entry, which receives that message as
  `ParamsInput.message`. A call for message `0` writes nothing, so register
  the same params builder as the operation's extractor.
- One record per message: put everything about a message into one call. A
  second call for the same message writes nothing and logs a WARNING.
- It writes nothing, with a WARNING, in any other kind of call: a unary
  request, a server stream, or a REST request. It writes nothing, silently,
  before the first message, after the closing record, and in a handler that
  reads with `context.read()` rather than the request iterator.
- `params` must be a mapping with `str` keys.

```python
from notification_common.access_log import (
    AccessLogHooks,
    ParamsInput,
    record_request_message,
)


def _action_params(message) -> dict[str, object]:
    return {"action": message.action, "event_count": len(message.event_ids)}


def _opening_params(call: ParamsInput) -> dict[str, object]:
    return _action_params(call.message)  # Message 0, on the opening record.


ACCESS_LOG_HOOKS = AccessLogHooks(
    params_extractors={"manage_dead_lettered_events": _opening_params},
)


class DeadLetterServicer(DeadLetterServiceServicer):
    async def ManageDeadLetteredEvents(self, request_iterator, context):
        async for request in request_iterator:
            # Writes nothing for message 0, which the opening record covers.
            record_request_message(_action_params(request))
            yield await self._apply(request)
```

#### Recording a rejection

Middleware a service adds with `add_middleware` or `app.middleware("http")`
runs inside the access-log layer, so a request it answers before routing,
such as a `413` for an oversized body, is recorded as one call-level record
without any code.

`record_rejection(scope, status, *, message=None)`, from
`notification_common.access_log`, is for a service layer that answers a
request itself. Call it once your layer has decided to answer, before it
answers and before it reads any more of the request body, so the library
stops holding a copy of that body (see [Service hooks](#service-hooks)). The
request then writes **exactly one** call-level record, with the route's
`operation` when the request matched a route.

- In a layer inside the library's stack, it adds `message` as
  `response.detail.message`, and it marks as refused a request the layer
  answers after routing. The record is written when the request ends, with the
  status the response started with (`status` when none started).
- In a layer outside the library's layers (a subclass whose
  `build_middleware_stack` wraps `super().build_middleware_stack()`), which
  otherwise writes no record, it writes the record at once, with `status` and
  the app's `access_log_hooks()`.

Call it only when your layer answers the request: a request passed on to the
next layer afterwards is still recorded as refused. It does nothing while
access logs are off, for a non-HTTP scope, for an excluded path and for a
request the [operation filter](#operation-filter) drops, and it never raises.
The library's own authentication middleware calls it for its `401`s, with the
response's `detail` as the message.

Request-validation `422`s are call-level records because the REST server wraps
FastAPI's default `RequestValidationError` handler, with an unchanged
response. A service that registers its own `RequestValidationError` handler
keeps it, and its validation `422`s are then recorded as combined records,
unless the handler calls `record_rejection(request.scope, 422)` before it
answers.

```python
from starlette.responses import PlainTextResponse

from notification_common.access_log import record_rejection


async def refuse_too_large(scope, receive, send) -> None:
    record_rejection(scope, 413, message="Request body too large")
    await PlainTextResponse("Request body too large", 413)(scope, receive, send)
```

#### REST error messages

A REST request that fails can record a message, which its call-level record,
or its combined records when the status is `400` or more, carry as
`response.detail.message`; every item record of an unwound call repeats it. A
message given to `record_rejection` wins; otherwise the first of the others
the request records is kept:

- the `message` given to [`record_rejection`](#recording-a-rejection),
  including the authentication middleware's `401` text;
- for an exception that the error-handling middleware turns into a response,
  the same message a gRPC record of that exception carries: a library domain
  error's client message, `Internal Server Error` for any other `500`, and
  for a pydantic `ValidationError` or a `ValueError` or `PermissionError`
  that is not a domain error, the exception's description (its class, or a
  validation failure's locations and error types), never its text;
- the `detail` of an `HTTPException` that a handler or dependency raises,
  when it is a non-empty `str`, as it is. Any other `detail` records no
  message.

A request for an unknown route records only a `record_rejection` message, so
a `404` or `405` record carries none. A combined record with a status below
`400` carries none. The
`HTTPException` message comes from a wrapper the REST server installs over
FastAPI's default `HTTPException` handler, with an unchanged response. A
service that registers its own `HTTPException` handler keeps it, and its
`HTTPException`s then record no message.

### Telemetry settings

Tracing and metrics are switched on separately, and each is exported over
OTLP/gRPC (plaintext) when it is on:

- `tracing_enabled` (env `OMNI_EVENTS_TRACING_ENABLED`) turns on server spans,
  trace ids in log records, [trace context](#tracing) on outbound calls and
  published messages, and trace export to `otlp_tracing_endpoint` (env
  `OMNI_EVENTS_OTLP_TRACING_ENDPOINT`, default `localhost:4317`).
- `metrics_enabled` (env `OMNI_EVENTS_METRICS_ENABLED`) turns on the
  [metrics](#metrics) and their export to `otlp_metrics_endpoint` (env
  `OMNI_EVENTS_OTLP_METRICS_ENDPOINT`, default `localhost:4317`).
- `telemetry_enabled` (env `OMNI_EVENTS_TELEMETRY_ENABLED`, default `false`) is
  **deprecated**. It still supplies whichever of `tracing_enabled` and
  `metrics_enabled` is left unset, so a deployment that sets only it behaves as
  before. Set the two flags instead; `telemetry_enabled` will be removed in a
  later release.

`service_name` (env `OMNI_EVENTS_SERVICE_NAME`, default unset) is the name the
process reports as `service.name`, both on the OpenTelemetry resource of its
traces and metrics and in its JSON log records. Unset, empty or whitespace-only
means the `name` in the service's `pyproject.toml`; surrounding whitespace is
stripped. It changes those two values **only**: permission checks keep sending
the project name as the action's service, so existing permission policies are
unaffected. The autoscaler reads it too (see [Logging](#logging)).

`trace_sampling_ratio` (env `OMNI_EVENTS_TRACE_SAMPLING_RATIO`, default unset)
is the fraction of new traces to sample, from `0` to `1`. A request that
carries a sampling decision from its caller follows that decision instead.
Unset, empty or whitespace-only keeps the OpenTelemetry SDK's default sampler,
including any `OTEL_TRACES_SAMPLER` you set. A value outside `0` to `1` (or
`nan`, or `inf`) is rejected when the settings load, which stops the service at
startup. The ratio is read only when tracing is on.

There is no instrumentation-scope setting, so charts must expose no scope
value. The tracers and meters the library creates itself use the project name
as their scope, whatever `OMNI_EVENTS_SERVICE_NAME` says: the REST spans and
metrics, the gRPC server metrics, and the spans from the
`notification_common.observability.tracing` helpers (`trace_operation`,
`trace_async_function`), such as the RabbitMQ publish spans. Spans from
OpenTelemetry's own instrumentations, such as the gRPC server spans and the
aio-pika spans, keep that instrumentation's scope.

### Tracing

**Trace context.** gRPC and REST server spans continue the W3C
`traceparent`/`tracestate` a request carries, so the service's spans join its
caller's trace. A request without them starts a new trace.

With tracing on, the service also sends trace context outbound, on its HTTP
calls to other Omniverse services (see [Header forwarding](#header-forwarding))
and on the RabbitMQ messages it publishes. Outbound propagation, HTTP and
AMQP, is W3C trace context only: the library sends `traceparent` and
`tracestate`, and never propagates `baggage` itself. To keep it so, it sets
OpenTelemetry's propagator to W3C trace context alone, so while tracing is on
`OTEL_PROPAGATORS` is ignored and the `baggage` an inbound request or a
consumed message carries is not extracted into the trace context. When
`OTEL_PROPAGATORS` is set to anything other than `tracecontext` alone (letter
case and spaces around a name do not matter), the service logs a WARNING once
at startup saying that the variable is ignored. An empty or whitespace-only
value counts as unset and logs nothing. A `baggage` request header that the
operator lists in `OMNI_EVENTS_FORWARD_HEADERS` is still forwarded verbatim,
like any other listed header.

**REST spans.** `NotificationRestServer` traces every REST request itself;
the service registers nothing. Each request gets one span of kind SERVER,
named `{METHOD} {route template}` (for example `GET /api/v1/events/{eid}`), or
`{METHOD}` alone when no route matched, as for a 404 or 405. A method outside
the standard HTTP set is reported as `_OTHER`, and its span is named `HTTP`.
The span covers the whole request:

- CORS;
- authentication, so a `401` is traced;
- error handling;
- middleware the service adds with `add_middleware` after `create_app`;
- the route;
- a streamed or server-sent-event body, until the body ends or the client
  disconnects. A client disconnect is not an error.

Its attributes are:

- `http.request.method`;
- `http.route`, the matched route template including any `include_router`
  prefix, present only when a route matched;
- `http.response.status_code`;
- `http.url`: scheme, host and path, **never the query string**, so query
  parameters such as tokens do not reach the trace backend. The path is the raw
  request path, so path-parameter values are visible here, though never in
  `http.route` or the span name. A path parameter must therefore never carry
  a name, an email address or a storage path that names a user (see
  **Identities and payloads** in [Access logs](#access-logs));
- `error.type`, with the span's status set to ERROR, on a `5xx` response (the
  status code) or an exception (its class name).

**Excluded paths.** By default, requests to `/api/v1/health`,
`/api/v1beta/health`, `/docs`, `/openapi.json` and `/redoc` are not traced or
measured. `create_app(tracing_excluded_paths=[...])` replaces that list, so
include the defaults you still want excluded. Each entry matches the request
path exactly, not as a prefix or pattern. An excluded path produces no span and
no point in either REST histogram (see [Metrics](#metrics)).

On gRPC, the health, reflection and `ListServices` methods are excluded from
tracing and metrics.

**Upgrading from `create_tracing_middleware`.** The
`create_tracing_middleware` factory in
`notification_common.rest.middleware.tracing_middleware` has been removed, so a
service that imports it fails at import. Delete the import and the line that
registers the middleware: `NotificationRestServer` traces every REST request
itself (see **REST spans** above). Pass the paths you gave its
`excluded_paths` argument to `create_app(tracing_excluded_paths=[...])`
instead.

**Exception events.** When the library records an exception on a span (a REST
request span, a `trace_operation` or `trace_async_function` span, or the gRPC
server span for an exception a handler raised), the span's `exception` event
carries `exception.type` (the exception's class), `exception.message` (its
description, as under [Logging](#logging)) and `exception.stacktrace` (every
frame, without exception text). The ERROR status of a `trace_operation` or
`trace_async_function` span carries the same description; that of a REST span
carries none. When `ExceptionInterceptor` converts an exception, the gRPC
server span also gets `exception` events, which OpenTelemetry's gRPC
instrumentation records for the resulting `grpc.aio.AbortError`: their message
is grpc's fixed "Locally aborted.", and they never carry the handler's
exception. OpenTelemetry's aio-pika consumer span records an exception that
escapes a RabbitMQ consume callback with its text, so catch an exception that
can quote the message inside the callback.

For what a publish result means and what a failed result's `reason` says, see
**Publish results** under [Publishing events](#publishing-events).

**Publish spans.** `Publisher.publish` and `Publisher.batch_publish` give each
event a `publish_event` span. On success, its `event_published` event carries
`event_type` and `messaging.message.body.size` (the published body's length in
bytes) and nothing else. Neither the span nor the publisher's log lines carry
the message, the resource id or the principal. `str()` and `repr()` of an
`OmniEvent` give `OmniEvent(event_type='…')`; its wire form is
`encoded_for_publish()`, so use that wherever you need the encoded event.

**Sampling.** See `trace_sampling_ratio` under
[Telemetry settings](#telemetry-settings).

### Metrics

With metrics on, the library records these instruments, among others.

**gRPC.** Each carries `rpc.service`, `rpc.method`, `rpc.system`,
`rpc.grpc.status_code` and `rpc.grpc.server_error`.

- `rpc.server.calls` counts every call, of every kind, when it ends: OK,
  error or cancellation, except the two gRPC cases that write no access record
  either (see [Which calls produce records](#access-logs)): a unary-unary or
  server-streaming call whose request message the gRPC core rejects for its
  size, and one the client cancels before its request message arrives.
- `rpc.server.duration`, in milliseconds, measures **unary** calls only.
- `rpc.server.stream.duration`, in seconds, measures the lifetime of client-,
  server- and bidirectional-streaming calls, from the call's start to its end.
- `rpc.grpc.status_code` is the status the call ended with on the server,
  including a status the handler set with `context.abort()`. This is the
  status the client receives, except as noted below for an oversized message
  on a client- or bidirectional-streaming call. A call the client cancels,
  including a stream the client ends, carries `1` (`CANCELLED`) with
  `rpc.grpc.server_error="false"`, so stream-lifetime panels should not filter
  on status `0`.
- A unary-unary or server-streaming call whose request message fails to
  decode is counted once, in `rpc.server.calls` and in its duration histogram,
  with status `2` (`UNKNOWN`), the status the client receives, and
  `rpc.grpc.server_error="false"`: the client sent bytes that do not decode as
  the method's request, so the fault is the client's.
- A client- or bidirectional-streaming call whose request message fails to
  decode ends like any exception its handler raises, so it is counted with the
  status the client receives, `13` (`INTERNAL`), and
  `rpc.grpc.server_error="true"`.
- An oversized request message on a client- or bidirectional-streaming call
  is counted when the call ends with status `0` (`OK`) and
  `rpc.grpc.server_error="false"`, in `rpc.server.stream.duration`, not with
  the `8` (`RESOURCE_EXHAUSTED`) the client receives: the handler sees its
  request stream end normally, and the gRPC runtime gives the server no sign
  of the rejection.

**REST.** Each carries `http.request.method`, `http.route` (when a route
matched), `http.response.status_code` (when a response started) and
`error.type` (on a `5xx` response or an exception). No attribute carries the
query string.

- `http.server.request.duration`, in seconds, measures every response from a
  non-excluded path except server-sent events. Other streamed bodies count as
  ordinary requests, and their duration includes the streaming time.
- `http.server.stream.duration`, in seconds, measures responses whose
  `content-type` is `text/event-stream`, until the body ends or the client
  disconnects. A disconnect sets no `error.type`.
- A route's request rate and error rate are the **sum** of the counts of
  `http.server.request.duration` and `http.server.stream.duration`; its errors
  are the points that carry `error.type`.

**Buckets.** The two request histograms keep request-scale buckets that top
out at 10 s: `rpc.server.duration` uses the SDK's default boundaries (0 ms to
10 000 ms), and `http.server.request.duration` uses those OpenTelemetry
recommends for HTTP (0.005 s to 10 s). Streams are never recorded in them, so
a latency panel built on them measures request latency only.

Both stream histograms, `rpc.server.stream.duration` and
`http.server.stream.duration`, share the boundaries
`STREAM_DURATION_BUCKETS_S` from `notification_common.observability.stream_duration`:
0.1, 1, 5, 15, 30, 60, 120, 300, 600, 1800, 3600, 7200, 14 400, 28 800 and
86 400 s. A lifetime over 24 h lands in the overflow bucket. A service can
build its own stream-lifetime histograms with the same unit and boundaries:

```python
from opentelemetry import metrics

from notification_common.observability.stream_duration import (
    create_stream_duration_histogram,
)

meter = metrics.get_meter("my-service")
lifetime = create_stream_duration_histogram(
    meter, "my_service.stream.duration", "Lifetime of my_service streams."
)
lifetime.record(elapsed_seconds, attributes)
```

The boundaries travel with each instrument as a bucket-boundary advisory, so
any OpenTelemetry SDK meter provider applies them.

### Header forwarding

While the service handles a REST request or a gRPC call, it copies the request
headers the operator lists onto the calls it makes to other Omniverse services
on that request's behalf. With tracing on, those calls also carry W3C trace
context.

**Setting.**

| Setting | Env | Default | Platform chart key |
|---------|-----|---------|--------------------|
| `forward_headers` | `OMNI_EVENTS_FORWARD_HEADERS` | empty | `observability.headers.forward` |

- The value is a comma-separated list of header names, for example
  `OMNI_EVENTS_FORWARD_HEADERS=x-request-id,x-correlation-id`; JSON is not
  accepted. Whitespace around a name is ignored, blank and repeated entries are
  dropped, and names match request headers (gRPC metadata keys included)
  case-insensitively. The list is read once, at startup.
- Empty, the default: no header is captured or forwarded. W3C trace context
  still goes out with tracing on.
- An entry that is not a valid HTTP header name (one with a space, a quote or
  a bracket, as a JSON array has, for example) is rejected when the settings
  load, which stops the service, and the autoscaler too (see
  [Logging](#logging)).
- `authorization`, `proxy-authorization`, `cookie`, `set-cookie`,
  `traceparent` and `tracestate` are never forwarded. A listed one is dropped
  with one startup WARNING that names it. The library refuses no other header.

**What is copied.** Each listed header that the request carries, from the REST
request headers or the gRPC invocation metadata. It is captured before
authentication runs, so the user-info call that authenticates the request
carries it too.

- Values are copied verbatim. A header the request carries more than once is
  sent once, its values joined in arrival order with `", "`, and a header
  present with an empty value is sent empty.
- A gRPC binary (`-bin`) metadata value is sent in its base64 wire form.
- A REST header any of whose values is not valid UTF-8 is not sent at all,
  because the library never sends an altered value.

Forwarding never writes a forwarded value to a log, span, metric or access
record. A header the access-log [header map](#header-fields) also names is
recorded by that feature, on its own rules.

**Which calls carry them.** Only calls to other Omniverse services:

- the permission service's checks (see
  [`permissions_enabled`](#permissions_enabled)). A `permissions_client.can`
  check answered from its cache makes no call, and concurrent identical `can`
  checks share one call, which carries the headers of the request that made
  it;
- the user-info service's lookup in `userInfoService` mode;
- the service's own calls whose headers come from
  `header_forwarding.omniverse_call_headers` (below).

No other call carries them, or trace context from the library: not the
identity-provider calls (OpenID discovery, JWKS, the `opaque` mode's userinfo
endpoint), not the autoscaler's Kubernetes API calls and metrics scrapes, and
not any call the service builds without the helper, such as one to the
RabbitMQ management API. Use the helper on Omniverse-bound calls only.

**Trace context.** With tracing on, each of those calls carries the
`traceparent` of the span current when the call is made, and its `tracestate`
when it has one, so the called service's spans join the trace. This does not
depend on the list: it applies with an empty list, never copies the inbound
`traceparent`, and also applies to a call made outside any request by a task
with an active span of its own. The library injects W3C trace context only,
never `baggage` (see [Tracing](#tracing)); a `baggage` header reaches the
called service only when it is listed in `OMNI_EVENTS_FORWARD_HEADERS`, and is
then forwarded verbatim like any other listed header. With tracing off, no
trace header is added.

**The helper.** Build the headers of an Omniverse-bound call with
`omniverse_call_headers`, passing the call's own headers in:

```python
from notification_common import header_forwarding
from notification_common.http_client.http_client import http_client


async def list_grants(url: str, token: str) -> dict:
    headers = header_forwarding.omniverse_call_headers(
        {"Authorization": f"Bearer {token}"}
    )
    async with http_client.session.get(url, headers=headers) as response:
        response.raise_for_status()
        return await response.json()
```

- It returns a new dict on every call, built in this order: the forwarded
  headers, under lower-case names; then, with tracing on, the trace context;
  then the headers you pass.
- Names compare case-insensitively. A header you pass replaces a forwarded or
  injected header of the same name, whatever the letter case of either, and
  is sent once, with your value and spelling, so the call's own
  `Authorization` always wins. Pass your headers in rather than merging the
  result yourself, which would send both values when the two spellings
  differ in case.
- Passing `traceparent` or `tracestate`, in any letter case, makes the trace
  context yours: the helper injects neither, and sends yours as given.
- Pass a plain `dict`. The helper keeps one value per header name, so a
  multi-valued mapping such as aiohttp's `CIMultiDict` contributes only its
  first value for each name.
- Outside a request, with tracing off or no active span, it returns only the
  headers you pass (`{}` when you pass none).

**Tasks and threads.** The forwarded headers belong to the request's context.
These see them:

- the handler, a streamed or server-sent-event body, and every task they start
  with `asyncio.create_task`, so a permission check per event inside a
  long-lived stream carries the stream's headers;
- a REST route written as a plain function, which runs in a worker thread with
  a copy of the request's context.

These do not:

- code running in another task, such as a RabbitMQ consumer callback that
  feeds a stream;
- a gRPC handler written as a plain function, which gRPC runs in its thread
  pool without the request's context;
- code passed to `loop.run_in_executor`.

For those, take a snapshot in the request's task and apply it where the call
is made:

```python
from notification_common import header_forwarding


async def stream_events(queue) -> None:  # Runs in the request's task.
    forwarded = header_forwarding.snapshot_forwarded_headers()

    # The consumer runs this callback in a task of its own, which does not
    # inherit the request's context.
    async def on_message(message) -> None:
        with header_forwarding.use_forwarded_headers(forwarded):
            await check_event_permission(message)  # Carries the headers.

    await queue.consume(on_message)
    # ... stream the events until the client leaves.
```

- `snapshot_forwarded_headers()` returns a read-only mapping, empty outside a
  request. It holds the forwarded headers only, never trace context: a call
  inside the `with` block carries the trace context of the span current there.
- `use_forwarded_headers(headers)` applies only the names in the list,
  matched case-insensitively, so it can never add a credential; when two keys
  differ only in case, the later one wins. It restores the previous headers
  when the block exits, however it exits, and raises `TypeError` for a key or
  value that is not a `str`.

**Cautions.**

- The library checks header names, never values, so a forwarded value is
  whatever the caller sent. Any caller that reaches authentication can make
  the user-info call carry any value it chooses for a listed header, alongside
  the token it presented, and any authenticated caller can do the same for the
  permission calls made while serving it. The called service still verifies
  that token itself, but it should treat a forwarded header as asserted by
  the caller, not by this service.
- Do not list `host`, `content-type`, `content-length`, `transfer-encoding` or
  `connection`. They describe the inbound request, so copying them onto a call
  with a different destination and body breaks that call.

## Scripts for Projects Using notification-common

The notification-common library provides several reusable scripts that projects can use via `[project.scripts]`.

### Available Scripts

#### `start`
Runs the FastAPI app in uvicorn server for development purposes.

#### `lint`
Formats and lints the project, then checks file lengths.

**Usage in your project's `pyproject.toml`:**
```toml
[project.scripts]
lint = "notification_common.scripts.app_scripts:lint"
```

Run it from the project root (`uv run lint`). It runs `black .`, then
`flake8 .`, then the file-length check, on the current directory; a black or
flake8 failure stops it before the file-length check. The file-length check
prints every problem to stderr and fails lint.

**Limits.** A Python file fails the check when it is longer than:

- **1,000 lines** if any directory in its path from the project root is named
  `tests` or `conformance_tests`, at any depth (for example
  `tests/foo/test_bar.py` or `conformance_tests/src/conformance_tests/x.py`);
- **600 lines** otherwise, which includes test helpers kept outside those
  directories.

Lines are counted the way `wc -l` counts them. The limits are the same for
every project and cannot be configured.

**What is checked.** Every `.py` and `.pyi` file under the project root,
except:

- generated protobuf code (`*_pb2*.py`/`.pyi`), which is exempt by file name
  only: a name ending in `_pb2.py`, `_pb2.pyi`, `_pb2_grpc.py` or
  `_pb2_grpc.pyi`. No directory counts as generated code, so a hand-written
  file under `nvidia/` is checked;
- files in a skipped directory. These are `.git`, `.hg`, `.svn`, `.tox`,
  `.nox`, `.eggs`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`,
  `__pycache__`, `.bees`, `venv`, `build`, `dist`, `_build`, `htmlcov` and
  `node_modules` at any depth; any directory whose name starts with `.venv` or
  ends with `.egg-info`; any virtual environment (a directory holding a
  `pyvenv.cfg`); and any submodule or nested repository (a directory holding a
  `.git` entry). Symlinked directories are not followed.

flake8's `exclude` and `extend-exclude` are not consulted: a file you exclude
from flake8 is still length-checked. A file or directory the check cannot
read fails lint.

**Baseline for adoption.** A project that has files over a limit when it
adopts the check, for example on the notification-common upgrade that brings
the check in, fails lint until it splits them or lists them in a baseline
table in its `pyproject.toml`. To generate the table, run:

```bash
uv run python -m notification_common.scripts.file_length --print-baseline
```

It prints the table for every file currently over its limit, ignoring any
existing baseline, and edits nothing; paste the output into `pyproject.toml`.
When no file is over its limit, it prints nothing to stdout. A table looks
like this:

```toml
[tool.notification-common.file-length.baseline]
"app/big_module.py" = 854
"tests/test_big_module.py" = 3306
```

- Each key is a path relative to the project root with forward slashes,
  exactly as the check prints it, and each value is that file's length in
  lines.
- An entry must record its file's exact current length. Lint fails when a
  listed file grows; when it shrinks but is still over its limit (lower the
  entry to the number the message gives); when it is within its limit (remove
  the entry); and when the key names no checked file, such as a moved,
  deleted or misspelled path (remove the entry).
- A missing or empty table means there is no baseline.
  `[tool.notification-common.file-length]` accepts only the `baseline` table,
  and each value must be a positive whole number; anything else fails lint.

The baseline is for adoption only. Never add a file to it: split a file that
passes its limit later. Work toward an empty table, and remove the table once
it is empty.

**How to split.** Each failure message names the path to split into.

- **A source file** splits by responsibility into sibling modules or a package
  at its own path (`app/foo.py` becomes `app/foo/`), re-exporting its public
  names from the original import path so existing imports keep working; a
  test that patches a moved name must patch it in the module that now uses it,
  because patching the original path no longer reaches that code. An
  `__init__.py` splits into modules of its package.
- **A test module** (`test_*.py` or `*_test.py`) splits into a feature-based
  test package that mirrors the source layout: `tests/foo/test_bar.py`
  becomes `tests/foo/bar/test_<feature>.py`, with fixtures that more than one
  of the new modules uses in `tests/foo/bar/conftest.py`.
- **A `conftest.py`** splits by moving each fixture into the `conftest.py` of
  the subpackage whose tests use it, keeping only the fixtures that test
  modules beside it, or tests in more than one subpackage, use.
- **Any other file in a test directory**, such as a helper or an
  `__init__.py`, splits by responsibility like a source file.

#### `test`
Runs the test suite with coverage reporting.

#### `generate_openapi_yaml`
Generates an OpenAPI YAML specification from a FastAPI application.

**Usage in your project's `pyproject.toml`:**
```toml
[project.scripts]
generate_openapi_yaml = "notification_common.scripts.app_scripts:generate_openapi_yaml"
```

**Command-line options:**
- `-m, --module`: Python module path to import the FastAPI app from (default: `app.rest.rest_server`)
- `-a, --app`: Name of the FastAPI app variable in the module (default: `rest_server`)
- `-o, --output`: Output file path for the generated OpenAPI YAML (default: `openapi.yaml`)
- `-v, --verbose`: Enable verbose logging

**Environment variables:**
- `FASTAPI_MODULE`: Override the default module path
- `FASTAPI_APP_VAR`: Override the default app variable name

**Examples:**
```bash
# Generate with defaults (looks for app.rest.rest_server:rest_server)
uv run generate_openapi_yaml

# Generate with custom module and app variable
uv run generate_openapi_yaml -m my_app.server -a api_app -o docs/openapi.yaml

# Generate with verbose logging
uv run generate_openapi_yaml -v

# Use environment variables
export FASTAPI_MODULE=my_app.server
export FASTAPI_APP_VAR=api_app
uv run generate_openapi_yaml
```

#### `build_archive`
Builds the service's API archive zip for NGC distribution.

**Usage in your project's `pyproject.toml`:**
```toml
[project.scripts]
build_archive = "notification_common.scripts.build_archive:main"
```

Run it from the project root (`uv run build_archive`). It needs:

- the proto submodule checked out at `notification_protos/`. It supplies the
  protos and the developer guide's pages, which the archive carries as
  Markdown sources. No docs build runs, so the archive needs no docs tooling;
- a project name in `pyproject.toml` that contains `consumer` or
  `aggregation`, which selects the `consumer` or `publisher` protos;
- a license file, `LICENSE` or `LICENSE.txt`, in the project root.

It writes `<api name>-<version>.zip` to the project root, where the API name is
the project name with `event-` replaced by `notifications-` and `-service` by
`-api` (`event-consumer-service` 1.2.9 gives
`notifications-consumer-api-1.2.9.zip`). The archive holds:

| Source | Archive path |
|---|---|
| `notification_protos/protos/nvidia/omniverse/notifications/<consumer or publisher>/**/*.proto` | its path below `notification_protos/`, i.e. `protos/nvidia/omniverse/notifications/<consumer or publisher>/…` |
| the guide's pages, every `*.md` under `notification_protos/docs/docs/` except files named `README.md` (both matched in any letter case), plus every non-Markdown file there that a page names by its path | `docs/`, keeping its path below `notification_protos/docs/docs/` |
| `openapi.yaml` | `openapi/v1beta/openapi.yaml` |
| every file under `oss/` | the archive root, keeping its path below `oss/` |
| `LICENSE`, or `LICENSE.txt` when there is no `LICENSE` | `LICENSE` |
| `CHANGELOG.md` | `CHANGELOG.md` |

The archive carries the developer guide as Markdown, not the rendered site;
the rendered guide is published online, so link it from your `CHANGELOG.md`
for archive readers. A non-Markdown file under `notification_protos/docs/docs/`
ships only when a page names its path relative to that directory or to the
page's own directory: a top-level page that names `images/a.png`, or a page in
`guide/` that names `../images/a.png`, ships `images/a.png`, but a top-level
page that names just `a.png` does not. Nothing else under
`notification_protos/docs/` ships.

The archive always carries your license as `LICENSE`, so `oss/` needs no copy
of it. A missing proto directory, `openapi.yaml`, `oss/` or `CHANGELOG.md`
prints a warning and the archive is built without it.

**Refusals.** The archive must carry Apache-2.0 text only. The script writes no
archive, prints `Error creating archive: <reason>` to stderr and exits 1 when:

- any file under `notification_protos/docs/docs/` is a `.rst` or `.ipynb`
  file (in any letter case), whether or not a page names it. The archive
  ships Markdown pages only, so such a page would be missing from it. The
  message names each file. In `notification_protos`, convert it to a Markdown
  (`.md`) page;
- there is no guide page under `notification_protos/docs/docs/`, for example
  because the submodule is not checked out;
- there is neither a `LICENSE` nor a `LICENSE.txt`;
- the license, any file under `oss/`, a guide page or a file a page names is
  not UTF-8 text, such as a PDF, a `.docx` or a Latin-1 text file. The script
  cannot scan such a file for proprietary text, so it refuses it. A raster
  image a page names (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp` or `.bmp`, in
  any letter case) is exempt from this rule only; an `.ico` is not, so a page
  cannot use one. The message names each file. Convert it to UTF-8 text or
  remove it;
- an exempt image a page names is a PNG, by its content or by its `.png`
  name, and either carries compressed text metadata (a `zTXt` chunk or a
  compressed `iTXt` chunk), which the script cannot scan for proprietary
  text, or is not a well-formed PNG, for example because it is truncated, has
  bytes after its end, or is not a PNG at all despite its `.png` name. The
  message names each image and what was found in it. In `notification_protos`,
  remove the compressed text chunks, or re-save the image as a well-formed
  PNG;
- the license, any file under `oss/`, a guide page or a file a page names
  contains proprietary NVIDIA license text: any of the phrases "NVIDIA
  Software License Agreement", "Product-Specific Terms" and
  "LicenseRef-NvidiaProprietary" (the authoritative list is
  `notification_common.scripts.license_markers.PROPRIETARY_LICENSE_MARKERS`).
  Matching ignores case, whitespace, the common zero-width characters, soft
  hyphens, and the common hyphens and dashes, such as non-breaking hyphens, en
  and em dashes and minus signs, so a phrase still matches when it is wrapped
  across lines, even at its hyphen, or copied out of a PDF or a word
  processor. The message names each file and the phrases
  found in it. Replace that text with Apache-2.0 text or remove the file;
- a file under `oss/` would land on the archive's own `LICENSE` or
  `CHANGELOG.md`: `oss/LICENSE` or `oss/CHANGELOG.md` in any letter case, such
  as `oss/license`. Remove or rename it;
- a guide page, or a UTF-8 text file a page names, has a repo_docs
  conditional line: a line that starts, after any indentation, with `#only`
  or `#endonly` followed by whitespace or the end of the line. The online
  guide is rendered with such blocks removed, but the archive ships the
  guide's files as written, so the block's content would reach archive
  readers. A code comment such as `# Only receive events` is not one. The
  message names each `<file>:<line>`. In `notification_protos`, delete the
  block, or delete just its `#only` and `#endonly` lines if every reader may
  see its content.

Only the license, `oss/`, and the guide's pages and the files they name are
checked for proprietary text. Your `CHANGELOG.md` is not checked, so it may
name the proprietary license, for example when it records a relicensing.

## Project Structure

- `notification_common/`: Main package directory
- `tests/`: Test files
- `tools/`: Local development tools

## License

This project is licensed under the Apache License 2.0. See the [`LICENSE`](LICENSE)
file for the full text.

## Contributing

This project is currently not accepting contributions.