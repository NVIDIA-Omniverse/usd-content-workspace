# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The event-stream routes: the non-durable and durable SSE streams.

Their router is included first in the REST router in ``routes``.
"""

from typing import Optional, List

from fastapi import APIRouter, Request, Query, Depends, Header
from sse_starlette import sse

from app.lib.auth import authenticate
from app.lib.models.filter_group import FilterGroup
from app.lib.observability.access_log_hooks import (
    CONSUME_DURABLE_EVENTS,
    CONSUME_NON_DURABLE_EVENTS,
)
from app.lib.queue_ids import (
    QUEUE_ID_PATTERN,
    RECONNECT_TOKEN_MAX_LENGTH,
    RECONNECT_TOKEN_PATTERN,
)
from app.rest.handlers import non_durable_events_stream, durable_events_stream
from app.rest.models.sse_events import ConsumeEvent
from app.rest.route_common import (
    CHANNEL_POOL_EXHAUSTED_RESPONSE,
    INVALID_QUEUE_ID_RESPONSE,
    INVALID_RECONNECT_TOKEN_RESPONSE,
    STANDARD_ERROR_RESPONSES,
    check_durable_capacity,
    check_non_durable_capacity,
    http_bearer,
)

router = APIRouter()

# Additional note for streaming endpoints about authorization errors
STREAMING_AUTH_NOTE = (
    "\n\n**Note on Authorization During Streaming:**\n"
    "Authorization errors (401 or 403) can occur at any time during "
    "the streaming session, not just at the initial connection. For example, "
    "if an authentication token expires while the stream is active, the server "
    "will terminate the connection with an authorization error. Clients must "
    "handle this by reconnecting to the same queue with refreshed credentials. "
    "For non-durable queues, use the reconnect_token or Last-Event-ID to "
    "reconnect to the same queue. For durable queues, simply reconnect using "
    "the same queue_id."
)


async def _parse_new_filter_groups(
    filter_groups: Optional[str] = Query(
        default=None,
        max_length=65536,
        description="""URL-encoded JSON string containing an array of \
FilterGroup objects.
Each FilterGroup defines filters to apply to events based on the \
event type and optionally the resource id of the messages.
If omitted, all events will be received.

If using a reconnect_token to reconnect, then this field should be omitted unless
trying to change the filters from previous values.

**NOTE**: If you are using this request to change which
      filters are being used, you must also include the previous filter groups in
      the "previous_filter_groups" field.

**Example 1: Basic filter with a single resource filter**
```json
[
  {
    "event_type": "my.event.type",
    "filters": [
      {
        "filter_type": "starts_with_greedy",
        "resource_id": "folder/"
      }
    ]
  }
]
```

**Example 2: Filter with multiple resource filters (OR logic)**
```json
[
  {
    "event_type": "my.event.type",
    "filters": [
      {
        "filter_type": "starts_with_lazy",
        "resource_id": "folder1/"
      },
      {
        "filter_type": "eq",
        "resource_id": "specific/path"
      }
    ]
  }
]
```

**Example 3: Multiple event types with different filters**
```json
[
  {
    "event_type": "storage.created",
    "filters": [
      {
        "filter_type": "starts_with_greedy",
        "resource_id": "uploads/"
      }
    ]
  },
  {
    "event_type": "storage.deleted",
    "filters": [
      {
        "filter_type": "starts_with_lazy",
        "resource_id": "temp/"
      }
    ]
  }
]
```

See the **FilterGroup**, **ResourceFilter**, and **FilterType** \
schemas in the Components section below for the complete structure \
and field descriptions.""",
    ),
) -> Optional[List[FilterGroup]]:
    return await _parse_filter_groups(filter_groups)


async def _parse_prev_filter_groups(
    previous_filter_groups: Optional[str] = Query(
        default=None,
        max_length=65536,
        description="""Optional. Similar to filter_groups, \
a URL-encoded JSON string containing \
an array of FilterGroup objects.

If this request is being used to update which filters are being used,
in addition to specifying the new filter groups with the
"filter_groups" field, this field must be included and should contain
the previous filter groups.

See the **FilterGroup**, **ResourceFilter**, and **FilterType** \
schemas in the Components section below for the complete structure \
and field descriptions.""",
    ),
) -> Optional[List[FilterGroup]]:
    return await _parse_filter_groups(previous_filter_groups)


async def _parse_filter_groups(filter_groups) -> Optional[List[FilterGroup]]:
    """
    Parse the filter_groups query parameter into FilterGroup objects.

    :param filter_groups: JSON string representation of filter groups
    :return: FilterGroup: A list of FilterGroup objects or None if
                          no filter_groups provided
    """
    if not filter_groups:
        return None

    return FilterGroup.from_json_string(filter_groups)


# The operationId is the operation name this call's access records report, so
# changing it renames a published operation.
@router.get(
    "/events/stream",
    operation_id=CONSUME_NON_DURABLE_EVENTS,
    description=(
        "Starts a streaming session to receive events using a "
        "non-durable queue. This means that only events that occur "
        "while connected will be consumed." + STREAMING_AUTH_NOTE
    ),
    response_model=None,
    response_class=sse.EventSourceResponse,
    dependencies=[
        Depends(http_bearer),
        Depends(check_non_durable_capacity),
        Depends(authenticate),
    ],
    responses={
        200: {
            "description": "Server-Sent Events stream",
            "content": {
                "text/event-stream": {"schema": ConsumeEvent.simplified_schema()}
            },
        },
        400: {"description": "Invalid filter_groups parameter"},
        **INVALID_RECONNECT_TOKEN_RESPONSE,
        **STANDARD_ERROR_RESPONSES,
        **CHANNEL_POOL_EXHAUSTED_RESPONSE,
    },
)
async def stream_events(
    request: Request,
    filter_groups: Optional[List[FilterGroup]] = Depends(_parse_new_filter_groups),
    previous_filter_groups: Optional[List[FilterGroup]] = Depends(
        _parse_prev_filter_groups
    ),
    reconnect_token: str | None = Query(
        None,
        max_length=RECONNECT_TOKEN_MAX_LENGTH,
        pattern=RECONNECT_TOKEN_PATTERN,
        deprecated=True,
        description="Token for reconnecting to the same queue after disconnect. "
        "This is sent by the client when it is doing a manual reconnection, "
        "e.g. after a 401 error.\n\n"
        "**Deprecated: send the token in the `Last-Event-ID` request header "
        "instead.** This parameter still works and will keep working. The "
        "header carries the same token and supports the same operations, "
        "including a filter update.\n\n"
        "Also can be used to consume from the same queue in parallel by multiple "
        "simultaneous clients\n\n"
        "Pass back a token the server issued, verbatim. A token that is not 1 to "
        f"{RECONNECT_TOKEN_MAX_LENGTH} printable ASCII characters is rejected "
        "with a 422; the tokens this service issues are uuid4s, well inside "
        "that. A token of legal shape that names no queue is a 404, not a "
        "422.\n\n"
        "NOTE: the queues have a TTL that is configurable and has a 20 second "
        "default.",
    ),
    # Annotated as a plain `str` (not `str | None`) on purpose: the api-governance
    # OWASP ruleset (owasp:api1:2023-no-numeric-ids) matches every parameter
    # whose name ends in "-id" and requires its schema to carry an explicit
    # non-integer `type`; a nullable annotation renders as `anyOf` with no
    # top-level `type` and fails that check. The None default keeps it optional.
    last_event_id: str = Header(
        None,
        # The header carries the same value as the reconnect_token query
        # parameter, so it takes the same constraint -- otherwise it would be
        # an unvalidated way in to the same broker queue name.
        max_length=RECONNECT_TOKEN_MAX_LENGTH,
        pattern=RECONNECT_TOKEN_PATTERN,
        description="Reconnect token for resuming the same non-durable queue "
        "after a disconnect. Browsers send it automatically from the SSE event "
        "id during automatic reconnection, in which case the connection "
        "resumes with the filters it already had.\n\n"
        "To update the filters at the same time, send both `filter_groups` "
        "and `previous_filter_groups` alongside this header. Sending "
        "`previous_filter_groups` is what makes a request a filter update; "
        "without it, any `filter_groups` on the request are ignored and the "
        "stream resumes as-is.",
        # Published in the schema on purpose: the deprecation notice on the
        # query parameter points clients here, so the replacement carrier and
        # its constraints must be discoverable from the API document.
    ),
) -> sse.EventSourceResponse:
    """
    Stream events in real-time using Server-Sent Events (SSE).

    Starts a streaming session to receive events using a non-durable queue.
    This means that only events that occur while connected will be consumed.

    :param request: The incoming request
    :param filter_groups: Optional list of FilterGroup objects for event filtering.
    :param previous_filter_groups: Optional list of the prev FilterGroup objects
    before updating the event filtering.
    :param reconnect_token: Reconnect token from query parameter.
    :param last_event_id: Reconnect token from Last-Event-ID header.

    :return: EventSourceResponse: An SSE response streaming events
    """
    if last_event_id and not previous_filter_groups:
        # A browser's automatic SSE reconnect replays the original request
        # URL. For a stream opened as a fresh connect that URL carries the
        # filter_groups the stream was opened with and no
        # previous_filter_groups -- that is a plain reconnect, and passing
        # the filters on would fail as an incomplete filter update.
        # `previous_filter_groups` is what makes a request an update, so a
        # client that sends one has asked for an update deliberately and
        # gets one, whichever carrier brought the token. That is also the
        # one exception to the replay described above: an EventSource
        # opened on a filter-update URL replays `previous_filter_groups`
        # too, so its automatic reconnects re-run that update rather than
        # resuming as-is. Re-running is idempotent -- the same before/after
        # pair yields the same bindings to add and remove, and the queue is
        # already in that state.
        filter_groups = None

    return await non_durable_events_stream(
        request,
        filter_groups,
        previous_filter_groups,
        last_event_id or reconnect_token,
    )


# The operationId is the operation name this call's access records report, so
# changing it renames a published operation.
@router.get(
    "/events/stream-durable",
    operation_id=CONSUME_DURABLE_EVENTS,
    description=(
        "Starts a streaming session to receive events using a durable queue. "
        "This means any events that occurred since the queue was created "
        "with a call to the CreateDurableQueue endpoint will be received, "
        "even if the events occur while the client is disconnected."
        "\n\n**Message Acknowledgment:**\n"
        "Messages delivered over this SSE stream are acknowledged to the "
        "broker automatically by the server after a short delay. Clients "
        "do not need to (and cannot) acknowledge individual messages.\n\n"
        "There is no negative acknowledgment (nack) here either, so a "
        "message this stream delivers cannot be returned to the queue for "
        "redelivery.\n\n"
        "If your application requires explicit client-side acknowledgment "
        "of each message (e.g. to guarantee at-least-once processing), or "
        "needs to negatively acknowledge a message it failed to process so "
        "the broker redelivers it, use the gRPC "
        "`ConsumeDurableEventsWithAcks` RPC instead. Its request carries "
        "both `ack_delivery_tags` and `nack_delivery_tags`. That RPC uses "
        "a bidirectional stream, which keeps the acknowledgment on the same "
        "connection and works correctly across multi-pod deployments - a "
        "delivery tag is scoped to the broker channel that issued it, so a "
        "separate REST call could not settle it reliably."
        "\n\n**Queue Lifetime:**\n"
        "A durable queue that has gone without an attached consumer for the "
        "broker's configured idle window (24 hours by default; "
        "operator-tunable) is deleted by the broker along with any messages "
        "it still holds, and this endpoint then returns 404. Only an "
        "attached consumer keeps a queue alive - publishing to it and "
        "re-declaring it do not. A client recovers by calling the "
        "CreateDurableQueue endpoint again with the SAME queue_id and the "
        "SAME filter groups (the bindings are rebuilt from the filters), so "
        "it must persist both."
        "\n\n**Authorization:**\n"
        "The `consume-durable-queues` check runs before the stream opens and "
        "before the queue is looked up: a caller it refuses gets a 403 "
        "response, whether or not the queue exists, and only a caller it "
        "allows gets the 404 for a queue that does not exist. Where the "
        "deployment enforces per-queue authorization, the check names this "
        "queue." + STREAMING_AUTH_NOTE
    ),
    response_model=None,
    response_class=sse.EventSourceResponse,
    dependencies=[
        Depends(http_bearer),
        Depends(check_durable_capacity),
        Depends(authenticate),
    ],
    responses={
        200: {
            "description": "Server-Sent Events stream",
            "content": {
                "text/event-stream": {"schema": ConsumeEvent.simplified_schema()}
            },
        },
        **INVALID_QUEUE_ID_RESPONSE,
        404: {
            "description": (
                "Queue not found - the queue_id is unknown, or the queue was "
                "auto-deleted by the broker after going without an attached "
                "consumer for the idle window. Returned only to a caller "
                "permitted to consume from the queue. Recover by calling "
                "CreateDurableQueue again with the same queue_id and filter "
                "groups."
            )
        },
        **STANDARD_ERROR_RESPONSES,
        **CHANNEL_POOL_EXHAUSTED_RESPONSE,
    },
)
async def stream_durable_events(
    request: Request,
    queue_id: str = Query(
        ...,
        pattern=QUEUE_ID_PATTERN,
        max_length=200,
        description=(
            "The queue_id which was created with a call to CreateDurableQueue, "
            "and identifies the queue used for consuming durable events. "
            "It must match the shared character and length constraints (1-200 "
            "characters, each one of A-Z, a-z, 0-9, '.', '_', or '-').\n\n"
            "queue_ids share one deployment-wide namespace, so this must be the "
            "id of a queue that was created by (or for) your client; see the "
            "queue_id field of `POST /queues/durable`."
        ),
    ),
) -> sse.EventSourceResponse:
    """
    Stream events in real-time using Server-Sent Events (SSE) from a durable queue.

    Starts a streaming session to receive events using a durable queue.
    This means any events that occurred since the queue was created
    with a call to the CreateDurableQueue endpoint will be received,
    even if the events occur while the client is disconnected.

    A durable queue that has gone without an attached consumer for the
    broker's configured idle window (24 hours by default; operator-tunable)
    is deleted by the broker along with any messages it still holds, and
    this endpoint then returns 404. Only an attached consumer keeps a queue
    alive - publishing to it and re-declaring it do not. A client recovers
    by calling CreateDurableQueue again with the same queue_id and the same
    filter groups, because the bindings are rebuilt from the filters.

    The consume permission check runs before the stream opens and before the
    queue is looked up, so a refused caller gets a 403 response whether or
    not the queue exists, and only a permitted caller gets the 404.

    :param request: The incoming request
    :param queue_id: The queue ID created from a prior CreateDurableQueue call

    :return: EventSourceResponse: An SSE response streaming events
    """
    return await durable_events_stream(request, queue_id)
