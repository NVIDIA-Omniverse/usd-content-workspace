<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

(ecs-access-logs)=
# Access records

Access records are JSON lines on stdout that record each API call, for audit and usage reports.
They are off by default.

(ecs-access-logs-enable)=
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

(ecs-access-logs-format)=
## Format

Each record is one line shaped `{"type": "access", "access": {...}}`.
Select records in your log pipeline by `"type": "access"`; no other line has it.
Records carry no timestamp or service name, so use the ones your log agent adds.

| Field under `access` | Holds |
|---|---|
| `transport` | `REST` or `gRPC` |
| `operation` | The operation name, the same for both APIs (below) |
| `endpoint` | The REST route, for example `GET /api/v1beta/events/stream`, or the full gRPC method |
| `request.params.queue_id` | The durable queue, on the five durable-queue operations |
| `request.params.filter_groups` | The filters a non-durable stream opens with, a durable queue is created or updated with, or a gRPC filter update sets, up to 10 groups and 10 filters |
| `request.params.actions` | The dead-letter replays and discards a message asks for, up to 10 |
| `request.index` | `0` on a stream's opening record, or the message's position in the stream |
| `response.status` | The HTTP status, or the numeric gRPC status code |
| `response.final` | `true`, on a stream's closing record |
| `response.detail` | gRPC's status name in `code`; on most errors, on either API, a `message` |
| your header fields | The values of the headers you mapped |

Each listed filter group is `{"event_type": ..., "filters": [{"filter_type": ..., "resource_id": ...}]}`.
A non-durable stream's opening record whose `filter_group_count` is 0 is a reconnect that keeps the stream's earlier filters.
Each listed action has its `action`, `ACTION_REPLAY` or `ACTION_DISCARD`, and its `delivery_tag`.
After a session's first message, an action on a dead letter the session holds also names its `origin_queue` and, when the dead letter is an event, its `event_type` and `resource_id`.
A record also lists at most 8192 characters of event types, paths and queue names, counted as written.
`filter_group_count`, `filter_count` and `action_count` give the request's totals, so a list shorter than its count was cut.

| `operation` | gRPC method | REST route |
|---|---|---|
| `consume_non_durable_events` | `ConsumeNonDurableEvents` | `GET /api/v1beta/events/stream` |
| `consume_durable_events` | `ConsumeDurableEvents` | `GET /api/v1beta/events/stream-durable` |
| `consume_durable_events_with_acks` | `ConsumeDurableEventsWithAcks` | none |
| `create_durable_queue` | `CreateDurableQueue` | `POST /api/v1beta/queues/durable` |
| `update_durable_queue` | `UpdateDurableQueue` | `PATCH /api/v1beta/queues/durable` |
| `delete_durable_queue` | `DeleteDurableQueue` | `DELETE /api/v1beta/queues/durable` |
| `manage_dead_lettered_events` | `ManageDeadLetteredEvents` | none |

Routes under `/api/v1` report the same names.

Records hold, within those limits, the folder paths in the filters a call names and in the dead letters acted on, which can name people (paths may carry user names), so restrict who can read them.
They never hold an event's data or a reconnect token, and the service adds no caller identity or trace IDs; the headers you map are recorded as sent.
To join a record to other logs, map a correlation header such as `x-request-id`.

(ecs-access-logs-count)=
## Which calls write records

| Call | Records |
|---|---|
| A durable-queue create, update or delete | One |
| A consume or dead-letter browse stream | One when it opens and one, with `response.final`, when it ends; none per event |
| A filter update on a gRPC non-durable stream | One, with `request.index` and no `response` |
| A dead-letter message after the first that replays or discards | One, with `request.index` and no `response` |
| A call refused before it runs | One, with the refusal status |
| A call to an operation that `operations` leaves out | None |
| Health checks, the OpenAPI pages, the channel-pool metrics routes, gRPC reflection and the Discovery listing | None |

(ecs-access-logs-operations)=
## Choosing operations

Set `operations.include` to record only the listed operations, or `operations.exclude` to record all others; set at most one.
Use the `operation` names in the table above exactly, in the same case.

```yaml
observability:
  logging:
    access:
      operations:
        exclude: [consume_non_durable_events]
```

This drops the records of non-durable streams, often most of the calls.
A left-out call writes no record, even when it is refused.
Requests that match no endpoint are always recorded.
While records are on, a name the service does not publish fails `helm install` and `helm upgrade`, and the service refuses to start on it.
The install also fails, even while records are off, on a blank entry or on both lists set.

(ecs-access-logs-headers)=
## Header fields

Header names match in any case.
A header the request lacks leaves its field out.
A mapped header longer than 1024 characters as written is left out of the record; other mapped headers are kept.
Each mapped header can add up to about 1 KiB to every record; map only a few.
`Authorization`, `Proxy-Authorization`, `Cookie` and `Set-Cookie` are never copied.
Field names that clash with the built-in fields are ignored, with a `WARNING` at startup.
Mapping `Last-Event-ID`, which carries reconnect tokens, is refused: the install fails.
Do not map headers that carry names, email addresses or credentials.
