# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The dependencies and response definitions the REST route modules share.

``event_stream_routes`` and ``durable_queue_routes`` use them; their routers are
included in the REST router in ``routes``.
"""

from fastapi.security import HTTPBearer
from notification_common.rest import NotificationRestServer

from app.lib.rabbitmq import capacity_guard

# Security dependency for protected endpoints
http_bearer = HTTPBearer(auto_error=False)

# Get standard error responses from base class
STANDARD_ERROR_RESPONSES = NotificationRestServer.get_standard_error_responses()


def check_non_durable_capacity():
    """FastAPI dependency that rejects requests at non-durable capacity."""
    # REST/SSE streams are unconditionally re-routable (SDD SR-3.7): every
    # request is routed afresh, whether it arrives through the proxy or the
    # readiness-honoring in-cluster Service, and an SSE reconnect re-routes by
    # construction. Deliberately do NOT consult the X-Via-Proxy stamp the gRPC
    # path uses -- the chart stamps only the ConsumeNonDurableEvents route, so
    # testing for it here would misclassify every REST stream as pinned.
    capacity_guard.raise_if_at_capacity(re_routable=True)


def check_durable_capacity():
    """FastAPI dependency that rejects requests at durable capacity."""
    capacity_guard.raise_if_at_capacity(durable_pool=True)


def validation_error_response(description: str) -> dict:
    """
    Build a 422 response definition that names the field that failed.

    It replaces the generic "Validation Error" response FastAPI would
    generate, while carrying the same HTTPValidationError body that generic
    response would have carried, so the spec still tells a generated client
    what the 422 payload looks like.

    :param description: The field-naming summary shown in the spec.

    :return: A responses-dict fragment ready to splat into a route.
    """
    return {
        422: {
            "description": description,
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/HTTPValidationError"}
                }
            },
        }
    }


# Shared response definition for a queue_id that fails QUEUE_ID_PATTERN, used
# by every endpoint that accepts one.
INVALID_QUEUE_ID_RESPONSE = validation_error_response(
    "Invalid queue_id (failed pattern validation)"
)

# Shared response definition for a reconnect_token that fails
# RECONNECT_TOKEN_PATTERN, used by the non-durable streaming endpoint. The
# token becomes the broker's queue name, so the pattern is what keeps that
# name legal -- both its length and its alphabet.
INVALID_RECONNECT_TOKEN_RESPONSE = validation_error_response(
    "Invalid reconnect_token (failed pattern validation)"
)

# Shared response definition for channel pool exhaustion
CHANNEL_POOL_EXHAUSTED_RESPONSE = {
    503: {
        "description": (
            "Service Unavailable - The server's channel pool is "
            "exhausted. This is a temporary condition. Clients "
            "should retry the request with exponential backoff "
            "until the error no longer occurs."
        )
    }
}
