# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures shared by the ``DeadLetterConsumer`` test modules in this package."""

from unittest.mock import AsyncMock

import aio_pika
import pytest

from app.lib.rabbitmq.consumer_start import DeliveryBuffer
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from tests.fixtures.consumer_liveness import PUMP_CONSUMER_TAG


@pytest.fixture
def dlq_queue(mocker):
    """A mock DLQ aio-pika queue with a name."""
    queue = mocker.MagicMock(spec=aio_pika.abc.AbstractQueue)
    queue.name = "events.dlq"
    return queue


@pytest.fixture
def mock_consume_boundary(mocker, dlq_queue):
    """
    Drive the REAL ``_browse_with_client_acks`` against a fake message pump.

    ``_start_consuming_from_queue`` is replaced with one that returns a real
    ``DeliveryBuffer`` (pre-loaded by the test) plus a consumer tag; the
    cancel/prefetch-nack cleanup helpers are stubbed so no broker is touched.
    Returns the ``DeliveryBuffer`` so a test can enqueue mock messages.
    """
    messages_queue = DeliveryBuffer()

    async def fake_start(_queue):
        return messages_queue, PUMP_CONSUMER_TAG

    mocker.patch.object(
        DeadLetterConsumer,
        "_start_consuming_from_queue",
        new_callable=AsyncMock,
        side_effect=fake_start,
    )
    mocker.patch.object(
        DeadLetterConsumer, "_cancel_queue_consumer", new_callable=AsyncMock
    )
    mocker.patch.object(
        DeadLetterConsumer, "_nack_prefetched_messages", new_callable=AsyncMock
    )
    return messages_queue
