# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The REST router.

It includes the event-stream and durable-queue routers, in that order, then serves
health and the channel-pool metrics feed.
"""

import logging

from fastapi import APIRouter
from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector
from notification_common.rest.models.health_response import HealthResponse

from app.config import settings
from app.lib.rabbitmq import rabbitmq_connector
from app.rest import durable_queue_routes, event_stream_routes
from app.rest.models.channel_pool_metrics import ChannelPoolMetricsResponse

logger = logging.getLogger(__name__)

router = APIRouter()

# The include order is the route order, which openapi.yaml pins: the event streams,
# then the durable-queue routes, then the two routes declared below.
router.include_router(event_stream_routes.router)
router.include_router(durable_queue_routes.router)


@router.get(
    "/health",
    operation_id="health_check",
    description="Health check endpoint for the API",
    response_model=HealthResponse,
)
async def health_check() -> HealthResponse:
    """Health check endpoint."""
    return HealthResponse()


@router.get(
    "/metrics/channel-pool",
    operation_id="channel_pool_metrics",
    description=(
        "Returns the current channel pool utilization metrics. "
        "This endpoint is used by the autoscaler to make scaling decisions "
        "based on the channel pool capacity."
    ),
    response_model=ChannelPoolMetricsResponse,
)
async def channel_pool_metrics() -> ChannelPoolMetricsResponse:
    """
    Get non-durable channel pool utilization metrics.

    Reports the autoscaler's capacity signal in STREAM (client) slots, not
    channels: utilization percentage, streams in use, and effectively usable
    stream capacity. Counting streams keeps the signal truthful at any packing
    density -- once a channel carries more than one client, channel counts
    understate the real load.

    The signal keys on the non-durable pool alone. The durable pool has its
    own capacity budget, so durable checkouts must not move the non-durable
    scaling signal. The stream capacity reported here is the pool's
    max_pool_size * channel_client_limit, which is the SOFT threshold: the
    scaling and steering signal, which refuses nothing on its own. The pod's
    actual admission ceiling is the memory-safe stream cap, and that cap is
    deliberately not reported here -- adding pods relieves stream pressure,
    which is why streams are the autoscaler's input, while broker memory is
    fleet-wide and no number of extra pods relieves it.
    """
    by_pool = rabbitmq_connector.pool_stats_by_pool()

    # Unlike the capacity guard and the readiness servicer, this surface has
    # no fail-closed branch to fall into: a 500 here would drop the pod out
    # of the autoscaler's view entirely, so every read below is defensive and
    # degrades to zeros rather than raising. ChannelPoolMetricsResponse imposes
    # no magnitude ceiling on either count, so no pool size or memory cap an
    # operator can configure turns this surface non-200. The bounds that do
    # survive on the model -- ge=0 on both counts, plus le=100 on
    # utilization_percent -- are unreachable only because the clamps below
    # (max(0, ...) on each count and min(100, max(0, ...)) on the percentage)
    # guarantee it; dropping a clamp would put a ValidationError back in this
    # handler's path. In particular, the in-use count exceeding the reported
    # capacity is normal two-tier operation while the pod serves in the
    # overflow band, and is reported as-is.
    stats = by_pool.get(RabbitMQConnector.NON_DURABLE_POOL_NAME) or {}

    # Clamp to non-negative values defensively. The pool already refuses to
    # decrement a channel's client count below zero (it logs a double return
    # instead), so this floor is a guard for the model's ge=0, not a fix.
    streams_in_use = max(0, stats.get("total_client_count", 0))
    stream_capacity = max(1, stats.get("max_client_capacity", 1))

    # Subtract the readiness reserve so the autoscaler sees only effectively
    # usable capacity. The reserve is a count of non-durable stream slots,
    # subtracted from that pool's stream capacity. Subtracting it keeps the
    # autoscaler's view conservative, so the autoscaler reacts before the soft
    # threshold is reached. Slots within the reserve do still serve clients:
    # going unready removes the pod from the readiness-gated main Service
    # only, while the -envoy Service (publishNotReadyAddresses: true) keeps it
    # in Envoy's EDS cluster, so the pod keeps admitting -- pinned streams up
    # to the memory-safe stream cap, and re-routable ones up to the shed
    # threshold.
    reserve = settings.settings.readiness_min_available_channels
    effective_stream_capacity = max(0, stream_capacity - reserve)
    utilization_divisor = max(1, effective_stream_capacity)

    utilization_percent = min(
        100,
        max(0, (streams_in_use * 100) // utilization_divisor),
    )

    return ChannelPoolMetricsResponse(
        utilization_percent=utilization_percent,
        channels_in_use=streams_in_use,
        channels_total=effective_stream_capacity,
    )
