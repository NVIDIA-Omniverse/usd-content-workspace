(userinfo-service-access-logs-api-access-logs)=
# API Access Logs

An **access log** is a structured record of REST and gRPC service access: who called which
operation, the parameters that identify the request, and the status and outcome of the response.
Records cover both business calls the service processes and requests it rejects before the
requested operation runs — authentication failures, unknown routes and methods, and malformed
requests — so administrators can track and debug invalid access as well as successful calls. Access
logs are meant for audit trails and request-level troubleshooting, and are separate from the
operational logs and metrics described in
{ref}`Observability <userinfo-service-observability-observability>`. They are **disabled by
default**; when disabled, no access records are produced and the standard output carries only the
operational logs described in {ref}`Logging <userinfo-service-observability-logging>`. When
enabled, every qualifying call is logged unless an administrator narrows the log to selected
operations with the
{ref}`operation filter <userinfo-service-access-logs-filtering-operations>`.

Access records are emitted on the standard output alongside the operational logs, as a dedicated
record type a log pipeline can filter on, so no additional collector or endpoint is required. When
structured logging is enabled (see
{ref}`Logging <userinfo-service-observability-logging>`), each record is emitted as JSON.

(userinfo-service-access-logs-what-is-recorded)=
## What Is Recorded

When enabled, the service logs **all service access** except infrastructure and discovery
endpoints. Specifically:

- A record is produced for every business call the service accepts and processes, whether it
  succeeds or fails. This is a **combined** record carrying both `request` and `response`, because
  each published operation is a single request/response exchange.
- A record is also produced for a request the service **rejects before the requested operation
  runs**, so failed and invalid access is auditable — authentication failures
  (`401` / `UNAUTHENTICATED`), authorization failures (`403` / `PERMISSION_DENIED`), unknown routes and methods
  (`404` / `405` / `UNIMPLEMENTED`), malformed or unparseable requests (`400` / `INVALID_ARGUMENT`),
  rate limiting (`429`), and server errors (`500` / `INTERNAL`). A request rejected before its input
  is parsed — an unknown route or method, an unauthenticated REST call, or a malformed request —
  produces a **call-level** record: it carries `transport`, `endpoint`,
  header fields, `response`, and, when the request targets a published operation, `operation`, but
  **no `request`**, because no input was parsed. For an unknown REST route, an unsupported method, or
  an unknown gRPC method, `operation` is omitted and `endpoint` is the raw `{METHOD} {path}` (REST)
  or requested method path (gRPC) actually attempted.
- Records are **not** produced for infrastructure or discovery endpoints, even when they fail — the
  health and readiness probes, and the gRPC health, reflection, and capability-discovery services.
- Records are **not** produced for a call whose operation the
  {ref}`operation filter <userinfo-service-access-logs-filtering-operations>` drops, even when the
  service rejects the call before the requested operation runs (for example with `401` /
  `UNAUTHENTICATED`). A request that does not target a published operation has no `operation` and
  is logged whatever the filter contains.

Each record contains the following fields:

| Field | Description |
|---|---|
| `transport` | Which API surface served the call: `"REST"` for REST-over-HTTP, `"gRPC"` for gRPC. It tells a consumer how to read `response.status`. Always present. |
| `operation` | The human-readable name of the operation the call performs, independent of transport and API version: a REST endpoint and its gRPC method, in every API version, carry the same name. Names are the operation IDs of the published OpenAPI specification (for example `getUser` or `listGroupMembers`); the full list is in {ref}`Logged Operations <userinfo-service-access-logs-logged-operations>`. Omitted when the request does not target a published operation (an unknown route, an unsupported method, or an unknown gRPC method). |
| `endpoint` | Which endpoint served the call. For REST, the method and route template (for example `GET /api/v1beta/users/{userId}`), not the substituted URL — path parameter values appear in `request.params`. For gRPC, the full method path (for example `/nvidia.omniverse.userinfo.v1beta.UserInfoService/GetUser`). Calls to the `v1alpha` API carry their own `v1alpha` route or method path, so the API version a caller used is visible in every record. For a request that never matched a published operation, the raw method and path actually attempted. Always present. |
| `request.params` | The identifying inputs of the call: path parameters (such as `user_id`, `group_id`) and the query or message filters that were supplied (`email`, `display_name`, and the page size and page cursor). Empty when the operation has none. Absent entirely on a call-level record. |
| `response.status` | The call's terminal status: for REST the HTTP status code, for gRPC the numeric status code (`0` = OK). |
| `response.detail` | Present only when there is something to add: `item_count` for list operations, and, on failure, a human-readable `message`. gRPC records additionally carry `code`, the status name (`OK`, `NOT_FOUND`, `PERMISSION_DENIED`, ...). Omitted entirely when empty. |
| header fields | Extra top-level fields copied from request headers per the configured header map (see {ref}`Configuration <userinfo-service-access-logs-configuration>`), for example `ip` and `ua`. A field is omitted when its header is missing or empty. |

A REST record for a successful user lookup looks like this:

```json
{
  "type": "access",
  "access": {
    "transport": "REST",
    "ip": "203.0.113.10",
    "ua": "Mozilla/5.0",
    "operation": "getUser",
    "endpoint": "GET /api/v1beta/users/{userId}",
    "request": { "params": { "user_id": "abc-123" } },
    "response": { "status": 200 }
  }
}
```

A call-level record for an unauthenticated request omits `request` entirely:

```json
{
  "type": "access",
  "access": {
    "transport": "REST",
    "operation": "listUsers",
    "endpoint": "GET /api/v1beta/users",
    "response": { "status": 401, "detail": { "message": "missing or invalid Authorization header" } }
  }
}
```

A call-level record for an unknown route omits `operation` as well:

```json
{
  "type": "access",
  "access": {
    "transport": "REST",
    "endpoint": "GET /api/v1beta/no/such/path",
    "response": { "status": 404 }
  }
}
```

When structured logging is disabled (the default), the same record is rendered in the
human-readable text form used by the operational logs, with the `access` fields flattened into one
indented `key.path: value` line per value:

```text
2026-09-09T03:18:00.123456Z  INFO access:
    transport: REST
    ip: 203.0.113.10
    ua: Mozilla/5.0
    operation: getUser
    endpoint: GET /api/v1beta/users/{userId}
    request.params.user_id: abc-123
    response.status: 200
```

The `request.params` are recorded on a best-effort basis: they reflect only the inputs determined
before a failure occurred, so a call that fails early may record fewer parameters than a successful
one, and a call rejected before its operation runs records none at all.

(userinfo-service-access-logs-what-is-never-logged)=
## What Is Never Logged

Access records are deliberately minimal. They never contain:

- **Credentials** — the `Authorization` header, bearer tokens, or cookies are never copied,
  regardless of the header map.
- **Response bodies** — user, group, and membership payloads are never logged; only a count of
  the items a list returned appears in `response.detail`.

(userinfo-service-access-logs-logged-operations)=
## Logged Operations

The table below summarizes what each published operation records. REST and gRPC behave
identically; the gRPC method that corresponds to each REST endpoint is listed alongside it, and both
record the same `operation` in every API version. The `operation` column is the complete set of
operation names the service publishes, and the only names the
{ref}`operation filter <userinfo-service-access-logs-filtering-operations>` accepts; the names stay
the same across releases.

| `operation` | Endpoint · gRPC method | `request.params` | Success `response.detail` |
|---|---|---|---|
| `getCurrentUser` | `GET /users/me` · `GetCurrentUser` | (none) | (none) |
| `listUsers` | `GET /users` · `ListUsers` | supplied `email`, `display_name`, page size, page cursor | `item_count` |
| `getUser` | `GET /users/{userId}` · `GetUser` | `user_id` | (none) |
| `listUserGroups` | `GET /users/{userId}/groups` · `ListUserGroups` | `user_id`, supplied `display_name`, page size, page cursor | `item_count` |
| `getUserGroup` | `GET /users/{userId}/groups/{groupId}` · `GetUserGroup` | `user_id`, `group_id` | (none) |
| `listGroups` | `GET /groups` · `ListGroups` | supplied `display_name`, page size, page cursor | `item_count` |
| `getGroup` | `GET /groups/{groupId}` · `GetGroup` | `group_id` | (none) |
| `listGroupMembers` | `GET /groups/{groupId}/users` · `ListGroupMembers` | `group_id`, supplied `email`, `display_name`, page size, page cursor | `item_count` |
| `getGroupMember` | `GET /groups/{groupId}/users/{userId}` · `GetGroupMember` | `group_id`, `user_id` | (none) |

A `HEAD` request to one of these REST endpoints is served as the corresponding `GET` and records the
same `operation`.

On any error, `response.status` carries the status code and `response.detail.message` describes the
failure; the logged message may be more specific than the generic message returned to the caller.
For gRPC, `response.detail.code` carries the status name.

Requests that do not match any operation above — unknown paths, unsupported methods, and unknown
gRPC methods — are still logged as **call-level** records with the raw requested `endpoint`, no
`operation`, the resulting error `response`, and no `request.params`. Unauthenticated REST calls
and malformed calls to an operation above are also call-level records, but keep that operation's
`operation` and `endpoint`. Infrastructure and discovery endpoints (the health and readiness probes
and the gRPC health, reflection, and capability-discovery services) are never logged, even on
failure.

(userinfo-service-access-logs-configuration)=
## Configuration

Access logging exposes four settings: a master switch, disabled by default; a header map that
selects which request headers are copied onto each record as top-level fields; and an include list
and an exclude list of operation names that narrow the log to selected operations.

| Setting | Helm value (`observability.logging.access.*`) | Default | Description |
|---|---|---|---|
| Enable access logs | `enabled` | `false` | When `false`, no records are produced. When `true`, records are produced for qualifying calls. |
| Header map | `headers` | `{}` | Map of access-record field name to request header name. Each present header is copied as a top-level field. `Authorization` and `Cookie` are never copied, and the reserved names `transport`, `operation`, `endpoint`, `request`, and `response` are ignored. Header names match case-insensitively. |
| Include operations | `operations.include` | `[]` | Operation names to log. When non-empty, only these operations, and requests that do not target a published operation, are logged. Must be empty when `operations.exclude` is set. |
| Exclude operations | `operations.exclude` | `[]` | Operation names never logged. Must be empty when `operations.include` is set. |

The settings render as environment variables in the reader and writer pod specifications; the
header map and the operation lists render only while access logging is enabled, and each operation
list only when it is non-empty. Changing a rendered setting and upgrading the release therefore
rolls the pods automatically. Each value takes effect when the pod starts. Only the readers serve
the REST and gRPC APIs, so only the readers produce access records.

(userinfo-service-access-logs-configuring-access-logs-in-the-helm-chart)=
### Configuring Access Logs in the Helm Chart

Add the settings under `observability.logging.access` in `userinfo-values.yaml`. The example below
enables access logging and copies the caller IP and user agent onto each record:

```yaml
observability:
  logging:
    access:
      enabled: true
      headers:
        ip: "x-forwarded-for"
        ua: "user-agent"
```

Install or upgrade the release with the same commands used for the synchronized directory
deployment in
{ref}`User Info Service Configuration <userinfo-service-deployment-user-info-service-configuration>`.

(userinfo-service-access-logs-filtering-operations)=
### Filtering Operations

The operation filter keeps only the operations an administrator needs in the access log, or drops
the ones they do not. It selects calls by their `operation` name, and at most one of its two lists
may be set:

- When both lists are empty (the default), every qualifying call is logged.
- When `operations.include` is set, only the operations it names are logged.
- When `operations.exclude` is set, every operation except the ones it names is logged.

An entry matches only an exact operation name from
{ref}`Logged Operations <userinfo-service-access-logs-logged-operations>`, including letter case:
`getUser` matches, `GetUser` does not. Because the REST endpoint and the gRPC method of an
operation record the same name in every API version, one entry covers the operation however it is
called. A filtered call is dropped completely, including when the service rejects it before the
requested operation runs, for example an unauthenticated call. Requests that do not target a
published operation — unknown paths, unsupported methods, and unknown gRPC methods — are logged
whatever the lists contain, so probing requests stay visible. The filter only removes records: the
infrastructure and discovery endpoints are never logged.

The chart and the service both check the filter:

- The chart refuses to render when a list is not a list of names, when an entry contains a comma,
  or when both lists are set. Blank entries are ignored, so a list that contains only blank
  entries, such as the one `--set observability.logging.access.operations.include={}` produces,
  counts as empty.
- When access logging is enabled, the reader and writer pods exit at startup with a
  `configuration error` message when a list names an unknown operation, or when both lists are set.
  The message names the unknown entry and lists the published operation names. When access logging
  is disabled, the service ignores the lists.

The example below logs only the lookups of the caller's own account and of individual users:

```yaml
observability:
  logging:
    access:
      enabled: true
      operations:
        include:
          - "getCurrentUser"
          - "getUser"
```

The example below logs everything except the user and group listings:

```yaml
observability:
  logging:
    access:
      enabled: true
      operations:
        exclude:
          - "listUsers"
          - "listGroups"
```

On the command line, pass a list in braces, for example
`--set 'observability.logging.access.operations.include={getCurrentUser,getUser}'`.

(userinfo-service-access-logs-see-next)=
## See next

- {ref}`Troubleshooting and Error Behavior <userinfo-service-troubleshooting-troubleshooting-and-error-behavior>`
