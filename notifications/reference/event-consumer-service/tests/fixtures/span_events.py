# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
An event that carries a sentinel in every field that must stay out of a
stream's span events, and readers for the span events the OTel SDK records.

A streamed message adds one ``message_streamed`` event to its stream's span,
whose attributes are the message's kind, published types, count and size and
nothing else. The tests that pin that stream ``SENTINEL_EVENT`` and look for
its sentinels in every recorded span-event value. The ``recorded_spans``
fixture that records the spans is in ``tests/app/conftest.py``.
"""

from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

#: The event's published type, which a span event may carry. It contains none
#: of the sentinels below, so finding it does not read as a leak.
SENTINEL_EVENT_TYPE = "omni.sentinel.published-type"

#: Text in the event's body.
SENTINEL_BODY = "sentinel-body-text"

#: A user name in the event's resource path.
SENTINEL_USER = "sentinel-user-name"
SENTINEL_RESOURCE = f"/Users/{SENTINEL_USER}/scene.usd"

#: The principal that published the event.
SENTINEL_PRINCIPAL = "sentinel-principal-id"

#: What no span-event value may contain: the body, the path (by the user name
#: in it, so a URL-quoted path is caught too) and the principal.
SENTINELS = (SENTINEL_BODY, SENTINEL_USER, SENTINEL_PRINCIPAL)

#: An event as the broker delivers it, with a sentinel in each field that
#: must stay out of the span.
SENTINEL_EVENT = {
    "event_type": SENTINEL_EVENT_TYPE,
    "principal_identity": SENTINEL_PRINCIPAL,
    "occurred_at": "2026-01-01T00:00:00Z",
    "published_at": "2026-01-01T00:00:01Z",
    "message": {"resource_address": SENTINEL_RESOURCE, "note": SENTINEL_BODY},
}

MESSAGE_STREAMED = "message_streamed"


def streamed_event_attributes(exporter: InMemorySpanExporter) -> list[dict]:
    """The attributes of every ``message_streamed`` span event, in order."""
    return [
        dict(event.attributes)
        for span in exporter.get_finished_spans()
        for event in span.events
        if event.name == MESSAGE_STREAMED
    ]


def span_event_values(exporter: InMemorySpanExporter) -> list[str]:
    """
    Every attribute value of every recorded span event, as text; a sequence
    value contributes each of its items.
    """
    values: list[str] = []
    for span in exporter.get_finished_spans():
        for event in span.events:
            for value in event.attributes.values():
                if isinstance(value, (list, tuple)):
                    values.extend(str(item) for item in value)
                else:
                    values.append(str(value))
    return values


def carries_any(values: list[str], needles: tuple[str, ...]) -> bool:
    """Whether any of ``values`` contains any of ``needles``."""
    return any(needle in value for value in values for needle in needles)
