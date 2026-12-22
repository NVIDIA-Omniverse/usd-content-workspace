# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import ChannelNotAvailableError
from notification_common.rabbitmq.channel_pool import ChannelInfo
from tests.rabbitmq.channel_pool.conftest import SHORT_WAIT_MS


@pytest_asyncio.fixture
async def multi_client_single_channel_pool(channel_pool, reinitialize_pool):
    """A channel pool with 1 channel that allows multiple clients per channel."""
    return await reinitialize_pool(
        channel_pool,
        rabbitmq_channel_pool_min_size=1,
        rabbitmq_channel_pool_size=1,
        rabbitmq_channel_client_limit=2,
    )


@pytest_asyncio.fixture
async def small_pool(channel_pool, reinitialize_pool):
    """A small channel pool with 2 channels."""
    return await reinitialize_pool(
        channel_pool,
        rabbitmq_channel_pool_min_size=2,
        rabbitmq_channel_pool_size=2,
        rabbitmq_channel_client_limit=3,
    )


@pytest_asyncio.fixture
async def timeout_pool(channel_pool, reinitialize_pool):
    """
    A strict channel pool with a short timeout for testing timeout scenarios.

    Strictness source: the process-global overflow switch is off, so a full
    pool blocks on the wait tier and then raises instead of packing past
    client_limit. reset_settings restores the global afterwards.
    """
    return await reinitialize_pool(
        channel_pool,
        rabbitmq_channel_pool_min_size=1,
        rabbitmq_channel_pool_size=1,
        rabbitmq_channel_wait_ms=100,
        rabbitmq_channel_overflow_enabled=False,
    )


@pytest.mark.asyncio
class TestGetChannel:
    """Test the get_channel method."""

    @pytest_asyncio.fixture(autouse=True)
    async def setup_initialized_pool(self, channel_pool):
        await channel_pool.initialize()

    async def test_returns_channel_from_pool(self, channel_pool):
        channel = await channel_pool.get_channel()

        assert channel is not None
        assert channel_pool._available_channels.qsize() == 19  # 20 - 1

    async def test_increments_client_count(self, channel_pool):
        channel = await channel_pool.get_channel()
        channel_info = channel_pool._all_channels[channel]

        assert channel_info.client_count == 1

    async def test_distributes_load_across_channels(self, channel_pool):
        common_settings.rabbitmq_channel_client_limit = 3

        # Get multiple channels - should use different channels first
        channel1 = await channel_pool.get_channel()
        channel2 = await channel_pool.get_channel()
        channel3 = await channel_pool.get_channel()

        # Should use different channels to distribute the load
        assert channel1 != channel2 != channel3
        assert channel_pool._available_channels.qsize() == 17  # 20 - 3

    async def test_prefers_channels_with_fewer_clients_when_reuse_needed(
        self, small_pool
    ):
        # Get 2 different channels first
        channel1 = await small_pool.get_channel()
        channel2 = await small_pool.get_channel()
        assert channel1 != channel2

        # Return one channel, so we have: channel1 (1 client), channel2 (1 client)
        await small_pool.return_channel(channel1)

        # The next request should reuse channel1 (which now has 0 clients)
        channel3 = await small_pool.get_channel()
        assert channel3 == channel1

        # Verify channel1 now has 1 client again
        channel_info = small_pool._all_channels[channel1]
        assert channel_info.client_count == 1

    async def test_allows_multiple_clients_per_channel(
        self, multi_client_single_channel_pool
    ):
        # The first request should get the only channel
        channel1 = await multi_client_single_channel_pool.get_channel()

        # Second request should get the same channel since no others available
        channel2 = await multi_client_single_channel_pool.get_channel()

        assert channel1 == channel2
        channel_info = multi_client_single_channel_pool._all_channels[channel1]
        assert channel_info.client_count == 2

    async def test_creates_new_channel_when_pool_not_full(
        self, channel_pool, mock_connection_with_factory, channel_collector
    ):
        # Exhaust initial pool
        await channel_collector(channel_pool, 20)  # min_pool_size

        # Get one more - should create a new channel
        await channel_pool.get_channel()

        assert (
            mock_connection_with_factory.channel.call_count == 21
        )  # 20 initial + 1 new
        assert len(channel_pool._all_channels) == 21

    async def test_raises_error_when_pool_exhausted_and_timeout(self, timeout_pool):
        """The strict pool (overflow global off) still times out and raises."""
        # Get the only available channel
        await timeout_pool.get_channel()

        # Try to get another - should time out
        with pytest.raises(ChannelNotAvailableError):
            await timeout_pool.get_channel()

    async def test_raises_error_when_pool_closed(self, channel_pool):
        channel_pool._closed = True

        with pytest.raises(ChannelNotAvailableError):
            await channel_pool.get_channel()

    async def test_removes_closed_channels_from_pool(
        self, channel_pool, mock_connection_with_factory, mock_channel_factory
    ):
        # Get a channel
        channel = await channel_pool.get_channel()

        # Mock the channel as closed
        # noinspection PyPropertyAccess
        channel.is_closed = True

        # Return it to make it available
        await channel_pool.return_channel(channel)

        # Try to get another channel - closed one should be removed,
        # and the new one created
        another_channel = await channel_pool.get_channel()

        # Should have removed the closed channel and created a new one
        assert another_channel != channel
        assert channel not in channel_pool._all_channels


@pytest.mark.asyncio
class TestReturnChannel:
    """Test the return_channel method."""

    @pytest_asyncio.fixture(autouse=True)
    async def setup_initialized_pool(self, channel_pool):
        await channel_pool.initialize()

    async def test_decrements_client_count(self, channel_pool):
        channel = await channel_pool.get_channel()
        await channel_pool.return_channel(channel)

        channel_info = channel_pool._all_channels[channel]
        assert channel_info.client_count == 0

    async def test_makes_channel_available_again(self, channel_pool):
        channel = await channel_pool.get_channel()
        await channel_pool.return_channel(channel)

        # Should be available again
        assert channel_pool._available_channels.qsize() == 20

    async def test_handles_multiple_clients_per_channel(
        self, multi_client_single_channel_pool
    ):
        channel1 = await multi_client_single_channel_pool.get_channel()
        # Must use the same channel
        channel2 = await multi_client_single_channel_pool.get_channel()

        assert channel1 == channel2

        # Return one client
        await multi_client_single_channel_pool.return_channel(channel1)

        channel_info = multi_client_single_channel_pool._all_channels[channel1]
        assert channel_info.client_count == 1
        assert channel_info.is_available is True

    async def test_ignores_unknown_channels(self, channel_pool):
        unknown_channel = AsyncMock()

        # Should not raise exception
        await channel_pool.return_channel(unknown_channel)

    @pytest_asyncio.fixture
    async def sibling_pools(self, configured_pool):
        """
        Two independently configured pools over the same connection.

        The connection hands out a fresh channel per call, so the two pools
        genuinely own disjoint channel objects - the shape the connector's
        try-each-pool return dispatch runs against.
        """
        pool_a = await configured_pool(
            pool_size=2, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        pool_b = await configured_pool(
            pool_size=2, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        return pool_a, pool_b

    @pytest_asyncio.fixture
    async def channel_owned_by_pool_a(self, sibling_pools):
        """A channel legitimately checked out of pool A, not of pool B."""
        pool_a, _ = sibling_pools
        return await pool_a.get_channel()

    async def test_ignores_a_channel_owned_by_a_sibling_pool(
        self, sibling_pools, channel_owned_by_pool_a
    ):
        _, pool_b = sibling_pools

        # Should not raise exception
        await pool_b.return_channel(channel_owned_by_pool_a)

    async def test_leaves_the_sibling_pools_stats_untouched(
        self, sibling_pools, channel_owned_by_pool_a
    ):
        """A foreign return must not inflate the receiving pool's availability."""
        _, pool_b = sibling_pools
        before = pool_b.pool_stats()

        await pool_b.return_channel(channel_owned_by_pool_a)

        assert pool_b.pool_stats() == before

    async def test_a_foreign_return_leaves_the_channel_checked_out_of_its_own_pool(
        self, sibling_pools, channel_owned_by_pool_a
    ):
        pool_a, pool_b = sibling_pools

        await pool_b.return_channel(channel_owned_by_pool_a)

        assert pool_a.pool_stats()["total_client_count"] == 1

    async def test_a_foreign_return_does_not_consume_the_owning_pools_return(
        self, sibling_pools, channel_owned_by_pool_a
    ):
        """The owning pool's own return is still the first one, and it counts."""
        pool_a, pool_b = sibling_pools
        await pool_b.return_channel(channel_owned_by_pool_a)

        await pool_a.return_channel(channel_owned_by_pool_a)

        assert pool_a.pool_stats()["total_client_count"] == 0

    async def test_the_owning_pool_makes_the_channel_available_again_afterwards(
        self, sibling_pools, channel_owned_by_pool_a
    ):
        pool_a, pool_b = sibling_pools
        await pool_b.return_channel(channel_owned_by_pool_a)

        await pool_a.return_channel(channel_owned_by_pool_a)

        assert pool_a.pool_stats()["available_channel_count"] == 1

    async def test_ignores_returns_when_pool_closed(self, channel_pool):
        channel = await channel_pool.get_channel()
        channel_pool._closed = True

        # Should not raise exception
        await channel_pool.return_channel(channel)

    async def test_removes_closed_channels(self, channel_pool):
        channel = await channel_pool.get_channel()
        # noinspection PyPropertyAccess
        channel.is_closed = True

        await channel_pool.return_channel(channel)

        assert channel not in channel_pool._all_channels

    async def test_double_return_does_not_go_negative(self, channel_pool):
        """Test that returning a channel twice doesn't cause negative client count."""
        channel = await channel_pool.get_channel()
        channel_info = channel_pool._all_channels[channel]
        assert channel_info.client_count == 1

        # First return - should decrement to 0
        await channel_pool.return_channel(channel)
        assert channel_info.client_count == 0

        # Second return - should be ignored and not go negative
        await channel_pool.return_channel(channel)
        assert channel_info.client_count == 0  # Should stay at 0, not go negative


@pytest.mark.asyncio
class TestGetBestAvailableChannel:
    """Test the _get_best_available_channel private method."""

    @pytest_asyncio.fixture(autouse=True)
    async def setup_initialized_pool(self, channel_pool):
        await channel_pool.initialize()

    async def test_returns_available_channel(self, channel_pool):
        channel_info = await channel_pool._get_best_available_channel()

        assert isinstance(channel_info, ChannelInfo)
        assert not channel_info.is_closed()

    async def test_creates_new_channel_when_none_available(
        self, channel_pool, mock_connection_with_factory
    ):
        # Exhaust available channels by giving them all max clients
        common_settings.rabbitmq_channel_client_limit = 1

        # Get all channels - _get_best_available_channel now atomically increments
        # client count, so each channel is at limit (1) after the call
        channels = []
        for _ in range(20):
            channel_info = await channel_pool._get_best_available_channel()
            channels.append(channel_info)

        # Get one more - should create a new channel since all others are at limit
        await channel_pool._get_best_available_channel()

        assert mock_connection_with_factory.channel.call_count == 21
        assert len(channel_pool._all_channels) == 21

    async def test_skips_closed_channels(self, channel_pool, mock_channel_factory):
        # Get a channel and mark it as closed
        channel_info = await channel_pool._get_best_available_channel()
        # noinspection PyPropertyAccess
        channel_info.channel.is_closed = True

        # Put it back in the available queue
        await channel_pool._available_channels.put(channel_info)

        # Get the best available should skip the closed one and create a new one
        new_channel_info = await channel_pool._get_best_available_channel()

        assert new_channel_info != channel_info
        assert not new_channel_info.is_closed()


@pytest.mark.asyncio
class TestCreateChannelInfo:
    """Test the _create_channel_info private method."""

    async def test_creates_channel_and_sets_qos(
        self, channel_pool, mock_connection_with_factory
    ):
        channel_info = await channel_pool._create_channel_info()

        assert isinstance(channel_info, ChannelInfo)
        assert channel_info.channel is not None
        # noinspection PyUnresolvedReferences
        channel_info.channel.set_qos.assert_called_with(
            prefetch_count=common_settings.rabbitmq_channel_prefetch_count
        )

    async def test_adds_channel_to_all_channels(self, channel_pool):
        channel_info = await channel_pool._create_channel_info()

        assert channel_info.channel in channel_pool._all_channels
        assert channel_pool._all_channels[channel_info.channel] == channel_info


@pytest.mark.asyncio
class TestRemoveChannelInfo:
    """Test the _remove_channel_info private method."""

    @pytest_asyncio.fixture
    async def channel_info_in_pool(self, channel_pool, mock_channel_info_factory):
        channel_info = mock_channel_info_factory()
        channel_pool._all_channels[channel_info.channel] = channel_info
        return channel_info

    async def test_removes_from_all_channels(self, channel_pool, channel_info_in_pool):
        await channel_pool._remove_channel_info(channel_info_in_pool)

        assert channel_info_in_pool.channel not in channel_pool._all_channels

    async def test_closes_channel(self, channel_pool, channel_info_in_pool):
        await channel_pool._remove_channel_info(channel_info_in_pool)

        # noinspection PyUnresolvedReferences
        channel_info_in_pool.channel.close.assert_called_once()

    async def test_handles_channel_not_in_pool(
        self, channel_pool, mock_channel_info_factory
    ):
        channel_info = mock_channel_info_factory()

        # Should not raise exception
        await channel_pool._remove_channel_info(channel_info)


@pytest.mark.asyncio
class TestCloseChannelInfo:
    """Test the _close_channel_info private method."""

    async def test_closes_open_channel(self, channel_pool, mock_channel_info_factory):
        channel_info = mock_channel_info_factory()

        await channel_pool._close_channel_info(channel_info)

        channel_info.channel.close.assert_called_once()

    async def test_skips_closed_channel(self, channel_pool, mock_channel_info_factory):
        channel_info = mock_channel_info_factory(is_closed=True)

        await channel_pool._close_channel_info(channel_info)

        channel_info.channel.close.assert_not_called()

    async def test_handles_close_errors(self, channel_pool, mock_channel_info_factory):
        channel_info = mock_channel_info_factory()
        channel_info.channel.close.side_effect = Exception("Close error")

        # Should not raise exception
        await channel_pool._close_channel_info(channel_info)
