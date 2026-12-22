# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest
import pytest_asyncio

from notification_common.config.common_settings import common_settings
from notification_common.rabbitmq.channel_pool import (
    ChannelPool,
    ChannelPoolConfig,
)


class TestChannelPoolInit:
    """Test ChannelPool initialization."""

    def test_init(self, channel_pool, mock_connection_with_factory):
        assert channel_pool._connection == mock_connection_with_factory
        assert isinstance(channel_pool._available_channels, asyncio.Queue)
        assert channel_pool._all_channels == {}
        assert channel_pool._initialized is False
        assert channel_pool._closed is False

    def test_exposes_the_config_it_was_built_with(self, mock_connection_with_factory):
        """
        Callers read a pool's limits back through .config, e.g. to tell
        RabbitMQConnector's two pools apart.
        """
        config = ChannelPoolConfig(client_limit=4)

        pool = ChannelPool(mock_connection_with_factory, config)

        assert pool.config is config

    def test_exposes_the_name_it_was_built_with(self, mock_connection_with_factory):
        """The name is what tells two pools' log lines apart in a timeline."""
        pool = ChannelPool(
            mock_connection_with_factory, ChannelPoolConfig(), name="durable"
        )

        assert pool.name == "durable"

    def test_name_is_none_when_the_pool_is_unnamed(self, channel_pool):
        assert channel_pool.name is None


@pytest.mark.asyncio
class TestInitialize:
    """Test the initialize method."""

    async def test_creates_min_pool_size_channels(
        self, channel_pool, mock_connection_with_factory
    ):
        common_settings.rabbitmq_channel_pool_min_size = 3

        await channel_pool.initialize()

        assert mock_connection_with_factory.channel.call_count == 3
        assert len(channel_pool._all_channels) == 3
        assert channel_pool._available_channels.qsize() == 3
        assert channel_pool._initialized is True

    async def test_sets_qos_on_channels(
        self, channel_pool, mock_connection_with_factory
    ):
        common_settings.rabbitmq_channel_pool_min_size = 1

        await channel_pool.initialize()

        # Get the created channel from the pool to verify it was called
        channel_info = await channel_pool._available_channels.get()
        # noinspection PyUnresolvedReferences
        channel_info.channel.set_qos.assert_called_with(
            prefetch_count=common_settings.rabbitmq_channel_prefetch_count
        )

    async def test_only_initializes_once(
        self, channel_pool, mock_connection_with_factory
    ):
        common_settings.rabbitmq_channel_pool_min_size = 2

        await channel_pool.initialize()
        await channel_pool.initialize()

        assert mock_connection_with_factory.channel.call_count == 2

    async def test_handles_concurrent_initialization(
        self, channel_pool, mock_connection_with_factory
    ):
        common_settings.rabbitmq_channel_pool_min_size = 2

        # Start multiple concurrent initializations
        tasks = [channel_pool.initialize() for _ in range(3)]
        await asyncio.gather(*tasks)

        # Should only initialize once
        assert mock_connection_with_factory.channel.call_count == 2
        assert channel_pool._initialized is True


@pytest.mark.asyncio
class TestCloseAll:
    """Test the close_all method."""

    @pytest_asyncio.fixture(autouse=True)
    async def setup_initialized_pool(self, channel_pool):
        await channel_pool.initialize()

    async def test_closes_all_channels(self, channel_pool, channel_collector):
        # Get some channels to track
        channels = await channel_collector(channel_pool, 3)

        await channel_pool.close_all()

        # All channels should be closed
        for channel in channels:
            channel.close.assert_called_once()

    async def test_clears_all_data_structures(self, channel_pool):
        await channel_pool.close_all()

        assert len(channel_pool._all_channels) == 0
        assert channel_pool._available_channels.qsize() == 0
        assert channel_pool._closed is True
        assert channel_pool._initialized is False

    async def test_handles_channel_close_errors(
        self, channel_pool, mock_channel_info_factory
    ):
        # Create a channel with close error
        channel_info = mock_channel_info_factory()
        channel_info.channel.close.side_effect = Exception("Close error")
        channel_pool._all_channels[channel_info.channel] = channel_info

        # Should not raise exception
        await channel_pool.close_all()

        assert channel_pool._closed is True
