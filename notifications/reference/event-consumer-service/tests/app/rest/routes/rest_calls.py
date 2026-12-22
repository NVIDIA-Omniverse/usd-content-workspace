# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The REST paths, the auth header and the per-route request helpers that the
route test modules, and other tests that call these routes, share. pytest does
not collect this module.
"""

METRICS_PATH = "/api/v1beta/metrics/channel-pool"
AUTH_HEADER = {"Authorization": "Bearer test-token"}

NON_DURABLE_STREAM_PATH = "/api/v1beta/events/stream"
DURABLE_STREAM_PATH = "/api/v1beta/events/stream-durable"
DURABLE_QUEUE_PATH = "/api/v1beta/queues/durable"
HEALTH_PATH = "/api/v1beta/health"

# The full response body of the metrics endpoint. The autoscaler reads these
# keys by name, so renaming one -- or adding a fourth -- is a protocol change.
METRICS_RESPONSE_KEYS = {
    "utilization_percent",
    "channels_in_use",
    "channels_total",
}


def request_non_durable_stream(client):
    """Issue the one request gated on the non-durable pool."""
    return client.get(NON_DURABLE_STREAM_PATH, headers=AUTH_HEADER)


# An id that passes QUEUE_ID_PATTERN, so a request carrying it is turned
# away only by whatever the test under way is actually exercising.
VALID_QUEUE_ID = "q"


def request_durable_stream(client, queue_id=VALID_QUEUE_ID):
    return client.get(
        DURABLE_STREAM_PATH, params={"queue_id": queue_id}, headers=AUTH_HEADER
    )


def request_create_durable_queue(client, queue_id=None):
    body = {"filter_groups": []}
    if queue_id is not None:
        body["queue_id"] = queue_id

    return client.post(DURABLE_QUEUE_PATH, json=body, headers=AUTH_HEADER)


def request_delete_durable_queue(client, queue_id=VALID_QUEUE_ID):
    return client.delete(
        DURABLE_QUEUE_PATH, params={"queue_id": queue_id}, headers=AUTH_HEADER
    )


# A small body PATCH /queues/durable accepts in either mode of the RabbitMQ
# management API switch: one new filter group, and current_filter_groups, which
# a deployment without the management API (the default) requires.
UPDATE_NEW_FILTER_GROUPS = [
    {"event_type": "test_event", "filters": [{"filter_type": "eq", "resource_id": "r"}]}
]


def request_update_durable_queue(client, queue_id=VALID_QUEUE_ID):
    return client.patch(
        DURABLE_QUEUE_PATH,
        json={
            "queue_id": queue_id,
            "current_filter_groups": [],
            "new_filter_groups": UPDATE_NEW_FILTER_GROUPS,
        },
        headers=AUTH_HEADER,
    )


def request_non_durable_stream_with_token(client, reconnect_token):
    """Pass the reconnect token the way a manually reconnecting client does."""
    return client.get(
        NON_DURABLE_STREAM_PATH,
        params={"reconnect_token": reconnect_token},
        headers=AUTH_HEADER,
    )


def request_non_durable_stream_with_last_event_id(client, reconnect_token):
    """
    Pass the same token the way a browser's SSE reconnect does.

    The value is encoded latin-1 and sent as BYTES rather than as ``str``.
    httpx refuses to encode a non-ASCII header value at all, while the wire
    format is latin-1 and Starlette decodes it as such -- so a ``str`` here
    could not express the non-ASCII header a real client genuinely can
    send, which is precisely the case the pattern exists to reject.
    """
    return client.get(
        NON_DURABLE_STREAM_PATH,
        headers={**AUTH_HEADER, "Last-Event-ID": reconnect_token.encode("latin-1")},
    )


# Every route gated on the durable pool. Keyed by name so a parametrized
# test reports which route drifted.
DURABLE_ROUTE_REQUESTS = {
    "stream_durable": request_durable_stream,
    "create_queue": request_create_durable_queue,
    "delete_queue": request_delete_durable_queue,
    "update_queue": request_update_durable_queue,
}
