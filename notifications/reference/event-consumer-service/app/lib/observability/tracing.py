# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Specialized tracing decorators for the event consumer service.

These decorators are tailored for specific streaming patterns used in this service:
- trace_sse_event_stream: For SSE and other message streaming scenarios
- trace_grpc_event_stream: For gRPC streaming methods

Each streamed message adds one ``message_streamed`` event to the stream's span.
The event carries a fixed set of non-identifying attributes: the message's
kind, its events' published types, a count and a size in bytes. It never
carries an event body, a resource id or path, a principal, or a reconnect
token, so a message's content never reaches the trace backend.
"""

import functools
import json
from typing import Any, AsyncGenerator, Callable

from notification_common.config.common_settings import common_settings
from notification_common.config.metadata import project_name
from notification_common.observability import safe_exceptions
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode


def trace_sse_event_stream(
    stream_name: str | None = None,
    attributes: dict[str, Any] | None = None,
):
    """
    Decorator for tracing SSE message streams.

    Creates a span for the entire stream lifecycle and adds a
    ``message_streamed`` event for each frame, with the attributes
    ``_sse_event_attributes`` returns.
    """

    def decorator(func: Callable):
        name = stream_name or f"{func.__name__}_stream"
        return _trace_message_stream(func, name, attributes, _sse_event_attributes)

    return decorator


def trace_grpc_event_stream(
    stream_name: str | None = None,
    attributes: dict[str, Any] | None = None,
):
    """
    Decorator for tracing gRPC streaming methods.

    Creates a span for the entire stream lifecycle and adds a
    ``message_streamed`` event for each response, with the attributes
    ``_grpc_event_attributes`` returns.
    """

    def decorator(func: Callable):
        name = stream_name or f"grpc.{func.__name__}"
        return _trace_message_stream(func, name, attributes, _grpc_event_attributes)

    return decorator


def _sse_event_attributes(item: Any) -> dict[str, Any]:
    """
    The span-event attributes of one SSE frame; never raises.

    - ``sse_event``: the frame's kind, its SSE ``event`` field (``connected``,
      ``event`` or ``error``).
    - ``event_type``: the published type of the event the frame carries, read
      from the JSON ``data``; on ``event`` frames only.
    - ``data_bytes``: the UTF-8 length of the frame's ``data``.

    The frame's ``id`` and the rest of its ``data`` are never read into an
    attribute: ``data`` holds the event body, the resource and the publishing
    principal, and a ``connected`` frame's ``id`` and ``data`` hold the raw
    reconnect token. A frame that cannot be read in full yields only the
    attributes that could be read, because this runs inside the stream and a
    raise here would end it.
    """
    attributes: dict[str, Any] = {}
    if not isinstance(item, dict):
        return attributes

    sse_event = item.get("event")
    if isinstance(sse_event, str):
        attributes["sse_event"] = sse_event

    data = item.get("data")
    if isinstance(data, str):
        attributes["data_bytes"] = len(data.encode("utf-8", errors="replace"))
        if sse_event == "event":
            event_type = _published_event_type(data)
            if event_type is not None:
                attributes["event_type"] = event_type

    return attributes


def _published_event_type(data: str) -> str | None:
    """The ``event_type`` of an SSE frame's JSON ``data``, or None; never raises."""
    # Any exception, not only a parse error: deeply nested data raises
    # RecursionError, and a raise here would end the stream.
    try:
        event_type = json.loads(data).get("event_type")
    except Exception:
        return None
    return event_type if isinstance(event_type, str) else None


def _grpc_event_attributes(response: Any) -> dict[str, Any]:
    """
    The span-event attributes of one gRPC stream response; never raises.

    - ``event_count``: the number of events in the response's ``events`` field,
      or 0 for a response that carries none (a dead-letter browse response
      has no ``events`` field at all).
    - ``event_types``: the published type of each of those events, in order;
      present only when the count is above 0.
    - ``response_bytes``: the response's serialized size.

    Nothing else from the response is read into an attribute: its events'
    bodies, resources and principals stay out of the span. A response that
    cannot be read in full yields only the attributes that could be read,
    because this runs inside the stream and a raise here would end it.
    """
    attributes: dict[str, Any] = {}
    try:
        events = list(response.events) if hasattr(response, "events") else []
    except Exception:
        events = None
    if events is not None:
        attributes["event_count"] = len(events)
        if events:
            try:
                attributes["event_types"] = [str(event.event_type) for event in events]
            except Exception:
                pass

    try:
        attributes["response_bytes"] = response.ByteSize()
    except Exception:
        pass

    return attributes


def _trace_message_stream(
    func: Callable,
    stream_name: str,
    attributes: dict[str, Any] | None,
    event_handler: Callable[[Any], dict[str, Any]],
) -> Callable:

    @functools.wraps(func)
    async def wrapper(*args, **kwargs) -> AsyncGenerator:
        if not common_settings.tracing_enabled:
            async for item in func(*args, **kwargs):
                yield item
            return

        tracer = trace.get_tracer(project_name())

        # start_as_current_span's defaults would write any exception's text
        # into the span's exception event and status description, so they are
        # off and the except clause below records the failure instead.
        with tracer.start_as_current_span(
            stream_name, record_exception=False, set_status_on_exception=False
        ) as span:
            if attributes:
                for key, value in attributes.items():
                    span.set_attribute(key, str(value))

            count = 0
            try:
                async for item in func(*args, **kwargs):
                    count += 1
                    event_attributes = event_handler(item)
                    span.add_event("message_streamed", event_attributes)
                    yield item

            except Exception as e:
                # One exception event and an ERROR status, both naming the
                # exception as describe_exception renders it: the text of an
                # exception the service did not compose is never used.
                safe_exceptions.record_exception(span, e)
                span.set_status(
                    Status(StatusCode.ERROR, safe_exceptions.describe_exception(e))
                )
                raise
            finally:
                span.set_attribute("message_count", count)

    return wrapper
