# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the ``RabbitMQBase`` test modules in this package."""

from unittest.mock import AsyncMock

import pytest

from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.consumer_start import DeliveryBuffer
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.consumer_liveness import (
    IDLE_POLL_NEVER_FIRES_SECONDS,
    PUMP_CONSUMER_TAG,
)


@pytest.fixture
def pump_boundary(mocker):
    """
    Drive the REAL consume generators against a controllable message pump.

    ``_start_consuming_from_queue`` is replaced with one returning a real
    ``DeliveryBuffer`` (pre-loaded by the test) plus a consumer tag; the
    cancel/prefetch-nack cleanup helpers are stubbed so no broker is touched.
    Returns the ``DeliveryBuffer`` so a test can enqueue mock messages.
    """
    messages_queue = DeliveryBuffer()

    async def fake_start(_queue):
        return messages_queue, PUMP_CONSUMER_TAG

    mocker.patch.object(
        RabbitMQBase,
        "_start_consuming_from_queue",
        new_callable=AsyncMock,
        side_effect=fake_start,
    )
    mocker.patch.object(RabbitMQBase, "_cancel_queue_consumer", new_callable=AsyncMock)
    mocker.patch.object(
        RabbitMQBase, "_nack_prefetched_messages", new_callable=AsyncMock
    )
    return messages_queue


@pytest.fixture
def authz_true():
    async def _check(_message):
        return True

    return _check


@pytest.fixture(autouse=True)
def _connector_open():
    RabbitMQBase.connector.closing = False
    yield
    RabbitMQBase.connector.closing = False


@pytest.fixture(params=["client acks", "delayed acks"])
def consume_loop(request, no_server_acks):
    """
    Build either durable consume loop with a chosen authorization check.

    ``no_server_acks`` keeps the delayed-ack loop from acking a yielded
    delivery mid-test, so it stays outstanding for the cleanup to decide
    about; the client-ack loop never reads that setting.
    """

    def _make(queue, authz_check, **kwargs):
        if request.param == "client acks":
            return RabbitMQBase._consume_with_client_acks(
                queue, authz_check, AckTracker(), **kwargs
            )
        return RabbitMQBase._consume_with_delayed_acks(queue, authz_check, **kwargs)

    return _make


@pytest.fixture
def quiet_liveness_poll(mocker):
    """
    Keep the idle liveness poll from firing.

    These tests are about the loop's own broker operations finding the
    channel dead, so the poll must not reach the verdict first.
    """
    mocker.patch.object(
        RabbitMQBase,
        "_liveness_poll_timeout",
        return_value=IDLE_POLL_NEVER_FIRES_SECONDS,
    )


@pytest.fixture
def stubbed_broker_helpers(mocker):
    """
    The consumer cancel and the prefetched-delivery drain that
    ``_parse_and_authorize``'s authorization-failure branch runs, stubbed so
    no broker is touched and a test can assert whether they were awaited.
    """
    mocker.patch.object(RabbitMQBase, "_cancel_queue_consumer", new_callable=AsyncMock)
    mocker.patch.object(
        RabbitMQBase, "_nack_prefetched_messages", new_callable=AsyncMock
    )
