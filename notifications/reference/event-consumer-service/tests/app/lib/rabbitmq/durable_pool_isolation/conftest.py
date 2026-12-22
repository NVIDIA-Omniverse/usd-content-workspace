# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The package's fresh-channel ``mock_conn`` override and the real-pool fixtures
the durable pool isolation tests share.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from notification_common.config.common_settings import common_settings

from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.durable_pool_isolation.rigs import (
    DURABLE_MIN_SIZE,
    DURABLE_POOL_SIZE,
    NON_DURABLE_MIN_SIZE,
    NON_DURABLE_POOL_SIZE,
    make_delivering_queue,
)


@pytest.fixture
def mock_channel_factory():
    """
    Build a fresh mock channel per call, as a real connection would.

    Each channel's ``declare_queue`` returns a fresh DELIVERING queue (see
    ``make_delivering_queue``) rather than a bare ``AsyncMock``, so the AC-8
    delivery and queue-CRUD arms can drive the real durable consume / CRUD paths
    -- both of which reach a queue via ``declare_queue`` -- to completion. This
    is inert for every pre-existing test: those never iterate a durable
    generator (so ``consume`` is never called) and assert only on ``set_qos``
    call lists and channel identity, neither of which this touches.
    """

    def create_mock_channel():
        channel = AsyncMock()
        channel.is_closed = False
        channel.set_qos = AsyncMock()
        channel.close = AsyncMock()
        channel.declare_queue = AsyncMock(
            side_effect=lambda *_args, **_kwargs: make_delivering_queue()
        )
        return channel

    return create_mock_channel


@pytest_asyncio.fixture
async def mock_conn(mock_channel_factory):
    """
    Override the root ``mock_conn`` with a fresh-channel-per-call connection.

    pytest resolves the nearest fixture definition, so the root autouse
    ``before_each`` -- which patches ``aio_pika.connect_robust`` to return
    ``mock_conn`` -- picks this up for every module of this package; the root
    fixture is untouched for every test outside it. It is defined in the
    package's ``conftest.py`` rather than in one module so that it applies to
    every module, and ``test_mocked_connection_hands_out_a_fresh_channel_per_call``
    guards it.
    """
    conn = MagicMock()
    conn.is_closed = False
    conn.channel = AsyncMock(side_effect=mock_channel_factory)
    conn.close = AsyncMock()
    return conn


@pytest.fixture
def small_pools(mocker):
    """
    Shrink both pools to a size a test can exhaust cheaply.

    Both pools resolve their limits late, from ``common_settings``, via
    ``ChannelPoolConfig`` / ``DurableChannelPoolConfig``, so patching these
    attributes is the supported knob for sizing them. ``min_size`` is the one
    limit read once, at ``initialize()``, so this must be in place before
    ``connect()``.
    """
    mocker.patch.object(
        common_settings, "rabbitmq_channel_pool_size", NON_DURABLE_POOL_SIZE
    )
    mocker.patch.object(
        common_settings, "rabbitmq_channel_pool_min_size", NON_DURABLE_MIN_SIZE
    )
    mocker.patch.object(
        common_settings, "rabbitmq_durable_channel_pool_size", DURABLE_POOL_SIZE
    )
    mocker.patch.object(
        common_settings, "rabbitmq_durable_channel_pool_min_size", DURABLE_MIN_SIZE
    )


@pytest_asyncio.fixture
async def connected_connector(small_pools):
    """The live connector singleton, with both real pools initialized."""
    await RabbitMQBase.connector.connect()
    return RabbitMQBase.connector
