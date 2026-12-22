<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(eas-access-logs)=
# Access records

Access records are JSON lines on stdout, one per API call or one per event of a batch, for audit and usage reports.
They are off by default.

(eas-access-logs-enable)=
## Turning them on

```yaml
observability:
  logging:
    access:
      enabled: true
      headers:
        ip: x-forwarded-for
        ua: user-agent
```

| Helm value | Default | What it does | Env var |
|---|---|---|---|
| `observability.logging.access.enabled` | `false` | Writes access records, whatever the log level and format. | `OMNI_EVENTS_ACCESS_LOG_ENABLED` |
| `observability.logging.access.headers` | `{}` | Copies request headers into each record: record field name → header name. | `OMNI_EVENTS_ACCESS_LOG_HEADERS` |
| `observability.logging.access.operations.include` | `[]` | Only these operations write records. | `OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS` |
| `observability.logging.access.operations.exclude` | `[]` | These operations write no records. | `OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS` |

While records are on, the default text access line for REST requests is turned off.

(eas-access-logs-format)=
## Format

Each record is one line shaped `{"type": "access", "access": {...}}`.
Select records in your log pipeline by `"type": "access"`; no other line has it.
Records carry no timestamp or service name, so use the ones your log agent adds.

| Field under `access` | Holds |
|---|---|
| `transport` | `REST` or `gRPC` |
| `operation` | `publish_event` or `batch_publish_events`, the same for both APIs |
| `endpoint` | The REST route, for example `POST /api/v1beta/events`, or the full gRPC method |
| `request.params.event_type` | The event type, when the request was valid |
| `request.params.resource_id` | The event's resource ID, unless it is too long to record |
| `request.index` | The event's position, on a batch's per-event records |
| `response.status` | The HTTP status, or the numeric gRPC status code |
| `response.detail` | gRPC's status name in `code`; on most errors, on either API, a `message`; for a call that succeeds, the event's `success` and any `failure_reason` |
| your header fields | The values of the headers you mapped |

Records hold each event's type and, unless it is too long to record, its resource ID, which can name people (paths may carry user names), so restrict who can read them.
They never hold the event's message or time, and the service adds no caller identity or trace IDs; the headers you map are recorded as sent.
To join a record to other logs, map a correlation header such as `x-request-id`.

(eas-access-logs-count)=
## Which calls write records

| Call | Records |
|---|---|
| A single publish | One |
| A batch of 1 to 1000 events that is authenticated (and, on REST, valid) | One per event, in order, each with `request.index` |
| Any other batch, or a request refused for a bad token, as too large (`413`) or as invalid on REST | One |
| A gRPC request over 4 MiB | None |
| A call to an operation that `operations` leaves out | None |
| Health checks, OpenAPI pages, gRPC reflection and the Discovery listing | None |

Each event's record says in `success` whether its event was published, and in `failure_reason` why not.
Every record of a batch that succeeds shows the call's status, `200` on REST or `0` (`OK`) on gRPC, even when events failed; a call that fails as a whole shows its error status on every record and has no `success`.

(eas-access-logs-operations)=
## Choosing operations

Set `operations.include` to record only the listed operations, or `operations.exclude` to record all others; set at most one.
Use the `operation` names exactly: `publish_event` and `batch_publish_events`.

```yaml
observability:
  logging:
    access:
      operations:
        exclude: [batch_publish_events]
```

This records only single publishes, so the Storage Service's calls, all batches, write none.
A left-out call writes no record, even when it is refused.
Requests that match no endpoint are always recorded.
While records are on, a name the service does not publish fails `helm install` and `helm upgrade`, and the service refuses to start on it.
The install also fails, even while records are off, on a blank entry or on both lists set.

(eas-access-logs-headers)=
## Header fields

Header names match in any case.
A header the request lacks leaves its field out.
A mapped header longer than 1024 characters as written is left out of the record; other mapped headers are kept.
Each mapped header can add up to about 1 KiB to every record; map only a few.
`Authorization`, `Proxy-Authorization`, `Cookie` and `Set-Cookie` are never copied.
Field names that clash with the built-in fields are ignored, with a `WARNING` at startup.
Do not map headers that carry names, email addresses or credentials.

(eas-access-logs-cost)=
## Cost

While records are on, the service holds a second copy of each recorded REST publish body until the request ends, and reads it again afterwards.
Allow more memory if your requests are large ({ref}`Scaling <eas-scaling-resources>`); a left-out operation adds none.
