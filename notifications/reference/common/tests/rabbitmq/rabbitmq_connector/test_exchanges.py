# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
class TestDeclareExchange:
    """
    The declaration borrows its channel from one explicitly-assigned pool:
    the non-durable one, so the durable pool stays at zero open channels
    until a durable checkout actually needs one.
    """

    @pytest.fixture(autouse=True)
    def setup_pools(self, rabbitmq, mock_chan):
        rabbitmq._channel_pool = AsyncMock()
        rabbitmq._channel_pool.get_channel.return_value = mock_chan
        rabbitmq._durable_channel_pool = AsyncMock()
        rabbitmq._durable_channel_pool.get_channel.return_value = mock_chan

    async def test_declares_topic_exchange(self, rabbitmq, mock_chan):
        await rabbitmq.declare_exchange()

        # noinspection PyUnresolvedReferences
        rabbitmq._channel_pool.get_channel.assert_called_once()
        mock_chan.declare_exchange.assert_called_once_with(
            "events", type="topic", durable=True
        )
        # noinspection PyUnresolvedReferences
        rabbitmq._channel_pool.return_channel.assert_called_once_with(mock_chan)

    async def test_doesnt_acquire_from_the_durable_pool(self, rabbitmq):
        await rabbitmq.declare_exchange()

        # noinspection PyUnresolvedReferences
        rabbitmq._durable_channel_pool.get_channel.assert_not_called()

    async def test_doesnt_return_a_channel_to_the_durable_pool(self, rabbitmq):
        await rabbitmq.declare_exchange()

        # noinspection PyUnresolvedReferences
        rabbitmq._durable_channel_pool.return_channel.assert_not_called()

    async def test_handles_no_pool(self, rabbitmq):
        rabbitmq._channel_pool = None
        # Should not raise exception
        await rabbitmq.declare_exchange()

    async def test_handles_no_pools_at_all(self, rabbitmq):
        rabbitmq._channel_pool = None
        rabbitmq._durable_channel_pool = None
        # Should not raise exception
        await rabbitmq.declare_exchange()


@pytest.mark.asyncio
class TestGetExchange:
    async def test_gets_exchange_from_channel(self, rabbitmq, mock_chan):
        mock_exchange = AsyncMock()
        mock_chan.get_exchange.return_value = mock_exchange

        result = await rabbitmq.get_exchange(mock_chan)

        mock_chan.get_exchange.assert_called_once_with("events")
        assert result == mock_exchange
