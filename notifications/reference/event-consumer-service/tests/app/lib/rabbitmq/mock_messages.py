# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mock aio-pika messages shared by the rabbitmq-layer tests."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock


class MockMessage:
    def __init__(self, body, delivery_tag=0):
        self.body = body
        self.delivery_tag = delivery_tag
        self.ack = AsyncMock()
        self.nack = AsyncMock()
        self.reject = AsyncMock()

    # noinspection PyUnusedLocal
    @asynccontextmanager
    async def process(self, requeue=True):
        yield


class MockMessageWithXDeath:
    """
    Mock message carrying ``x-death`` headers (and ``x-delivery-count``)
    so that reason/origin-queue decoding can be exercised by the Epic 2
    consume/replay work. Mirrors the ``MockMessage``/``MockAckableMessage``
    shape (body, delivery_tag, async ack/nack/reject, ``process`` async context
    manager). RabbitMQ records one ``x-death`` entry per dead-letter
    event; the most recent is first.
    """

    def __init__(self, body, delivery_tag=0):
        self.body = body
        self.delivery_tag = delivery_tag
        self.ack = AsyncMock()
        self.nack = AsyncMock()
        self.reject = AsyncMock()
        self.headers = {
            "x-death": [
                {
                    "queue": "origin-queue",
                    "reason": "rejected",
                    "count": 1,
                    "time": 1700000000,
                    "exchange": "events",
                    "routing-keys": ["events.foo"],
                }
            ],
            "x-delivery-count": 1,
        }

    # noinspection PyUnusedLocal
    @asynccontextmanager
    async def process(self, requeue=True):
        yield
