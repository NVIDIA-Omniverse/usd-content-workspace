# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""FastAPI routes for the event aggregation service."""

import logging

from fastapi import APIRouter, Depends
from fastapi.security import HTTPBearer
from notification_common.errors.errors import BadRequestError
from notification_common.rest.models.health_response import HealthResponse

from app.lib.auth.authenticate import authenticate
from app.lib.observability.access_log_hooks import BATCH_PUBLISH_EVENTS, PUBLISH_EVENT
from app.lib.observability.access_log_outcomes import (
    report_publishing_outcome,
    report_publishing_outcomes,
)
from app.lib.rabbitmq import publisher
from app.rest.helpers import event_to_omni_event, publishing_result_to_rest
from app.rest.models.batch_publish_models import (
    BatchPublishEventsRequest,
    BatchPublishEventsResponse,
)
from app.rest.models.event_models import STORAGE_EVENT_TYPES_TEXT
from app.rest.models.publish_event_models import (
    PublishEventRequest,
    PublishEventResponse,
)

# Security dependency for protected endpoints
http_bearer = HTTPBearer(auto_error=False)

logger = logging.getLogger(__name__)

router = APIRouter()

# Shared response definition for an oversize request body
PAYLOAD_TOO_LARGE_RESPONSE = {
    413: {
        "description": (
            "Content Too Large - The request body exceeds the configured "
            "OMNI_EVENTS_REST_MAX_REQUEST_BYTES limit (4 MiB by default). "
            "The request is refused before it is authenticated or parsed, so "
            "no event is published."
        )
    }
}

# Shared response definitions for authorization errors
AUTH_ERROR_RESPONSES = {
    401: {
        "description": (
            "Unauthorized - The request requires valid authentication "
            "credentials. This typically indicates a missing, invalid, "
            "or expired authentication token."
        )
    },
    403: {
        "description": (
            "Forbidden - The authenticated user does not have permission "
            "to access this resource or perform this operation."
        )
    },
}

# Shared wording for the per-event causes of a 400 on both publish routes: the
# values notification-common's OmniEvent requires beyond the request schema. The
# storage event types come from STORAGE_EVENT_TYPES_TEXT, which the Event model's
# resource description shares, so the wording follows the library when it adds
# one.
MISSING_EVENT_VALUE_CAUSES = (
    "a value the service requires: its message is an empty object, or its "
    f"event_type is {STORAGE_EVENT_TYPES_TEXT} "
    "and it has no resource or its resource.resource_id is empty."
)


# The operationId is the operation name this call's access records report, so
# changing it renames a published operation.
@router.post(
    "/events",
    operation_id=PUBLISH_EVENT,
    description=(
        "Publishes a single event to the notification service. "
        "The event will be routed to all appropriate consumers based "
        "on their filter subscriptions."
    ),
    response_model=PublishEventResponse,
    dependencies=[Depends(http_bearer)],
    responses={
        200: {"description": "Event successfully published"},
        400: {
            "description": (
                "Bad Request - The event is missing "
                f"{MISSING_EVENT_VALUE_CAUSES} Nothing is published."
            )
        },
        422: {"description": "Unprocessable Entity - Validation error"},
        500: {"description": "Internal Server Error"},
        **AUTH_ERROR_RESPONSES,
        **PAYLOAD_TOO_LARGE_RESPONSE,
    },
)
async def publish_event(
    body: PublishEventRequest, principal: str = Depends(authenticate)
) -> PublishEventResponse:
    """
    Publish a single event to the notification service.

    The event will be routed to all appropriate consumers based on their
    filter subscriptions. This endpoint returns after the event has been
    successfully published to the message broker.

    :param body: The event to publish
    :param principal: The calling principal, resolved by ``authenticate``
        before the request reaches this handler
    :return: A PublishEventResponse containing the publishing result
    """
    # Log a summary, not the request: the event's message and resource can
    # carry user identifiers and paths, which must not reach the logs. This is
    # the same line the gRPC servicer writes.
    logger.debug(
        "Received publish request for event_type %r", body.event.event_type[:64]
    )

    omni_event = await event_to_omni_event(body.event, principal)
    result = await publisher.publish(omni_event)
    report_publishing_outcome(result)
    rest_result = publishing_result_to_rest(result, body.event)

    return PublishEventResponse(result=rest_result)


# The operationId is the operation name this call's access records report, so
# changing it renames a published operation.
@router.post(
    "/events/batch",
    operation_id=BATCH_PUBLISH_EVENTS,
    description=(
        "Publishes multiple events to the notification service. Each event "
        "will be routed to all appropriate consumers based on their filter "
        "subscriptions. A request that fails its checks (see the error "
        "responses) is refused whole, and no event in it is published. "
        "Otherwise every event gets its own result, in request order. The "
        "events are published one after another, and one event's failure to "
        "publish does not stop the rest. The request succeeds (200) even when "
        "some or all of its events fail to publish, for example while the "
        "service is shutting down and publishes none of them, so check every "
        "result. The endpoint authenticates, checks permissions and acquires a "
        "broker channel once for the whole batch; because its events are "
        "published in turn, its latency is about the sum of theirs."
    ),
    response_model=BatchPublishEventsResponse,
    dependencies=[Depends(http_bearer)],
    responses={
        200: {
            "description": (
                "Events processed. Check the results list for "
                "individual publish outcomes."
            )
        },
        400: {
            "description": (
                "Bad Request - The batch has no events, or an event is missing "
                f"{MISSING_EVENT_VALUE_CAUSES} One such event refuses the whole "
                "batch, and no event in it is published."
            )
        },
        422: {"description": "Unprocessable Entity - Validation error"},
        500: {"description": "Internal Server Error"},
        **AUTH_ERROR_RESPONSES,
        **PAYLOAD_TOO_LARGE_RESPONSE,
    },
)
async def batch_publish_events(
    body: BatchPublishEventsRequest, principal: str = Depends(authenticate)
) -> BatchPublishEventsResponse:
    """
    Publish multiple events to the notification service.

    Every event is converted, and the batch's event types are permission
    checked, before any event is published, so one refused event refuses
    the whole batch. Every event then gets its own result, in request order:
    the events are published one after another on one broker channel, and
    one event's failure to publish does not stop the rest. A batch that
    cannot start (the service is shutting down, or no channel is available)
    gets a failed result for every event, and the response is still 200.
    Each event will be routed to all appropriate consumers based on their
    filter subscriptions.

    :param body: The batch of events to publish
    :param principal: The calling principal, resolved by ``authenticate``
        before the request reaches this handler
    :return: BatchPublishEventsResponse with results for each event
    """
    logger.debug(f"Received batch publish request with {len(body.events)} events")

    if not body.events:
        raise BadRequestError("Publish request must contain at least one event")

    omni_events = [await event_to_omni_event(event, principal) for event in body.events]
    results = await publisher.batch_publish(omni_events)
    report_publishing_outcomes(results)

    rest_results = [
        publishing_result_to_rest(result, event)
        for result, event in zip(results, body.events)
    ]

    return BatchPublishEventsResponse(results=rest_results)


@router.get(
    "/health",
    operation_id="health_check",
    description="Health check endpoint for the API",
    response_model=HealthResponse,
)
async def health_check() -> HealthResponse:
    """Health check endpoint."""
    return HealthResponse()
