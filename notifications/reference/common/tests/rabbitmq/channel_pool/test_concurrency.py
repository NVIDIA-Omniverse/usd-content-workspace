# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest

from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import ChannelNotAvailableError
from tests.rabbitmq.channel_pool.conftest import SHORT_WAIT_MS


@pytest.mark.asyncio
class TestIntegration:
    """Integration tests for the channel pool."""

    async def test_concurrent_get_and_return(self, channel_pool):
        """Test concurrent access to the pool."""
        await channel_pool.initialize()

        async def worker():
            channel = await channel_pool.get_channel()
            await asyncio.sleep(0.01)  # Simulate work
            await channel_pool.return_channel(channel)
            return channel

        # Run multiple workers concurrently
        tasks = [worker() for _ in range(10)]
        channels = await asyncio.gather(*tasks)

        # All should complete successfully
        assert len(channels) == 10
        # Should have 20 available channels (all returned)
        assert channel_pool._available_channels.qsize() == 20

    async def test_concurrent_get_respects_client_limit(
        self, reinitialize_pool, channel_pool
    ):
        """
        Test that concurrent get_channel calls respect client limit.

        This pins the race condition fix for the *strict* pool specifically:
        with the overflow band off, multiple concurrent coroutines must not
        exceed channel_client_limit, so only 2 of the 5 racers get in.
        Strictness source: the process-global overflow switch, set off below.
        The overflow-enabled twin -- where every racer is admitted -- is
        test_concurrent_get_admits_every_client_when_overflow_is_on, below.
        """
        pool = await reinitialize_pool(
            channel_pool,
            rabbitmq_channel_client_limit=2,
            rabbitmq_channel_pool_min_size=1,
            rabbitmq_channel_pool_size=1,
            rabbitmq_channel_overflow_enabled=False,
        )

        # Get channels concurrently - with only 1 channel and limit of 2,
        # only 2 clients should be able to get the channel
        async def get_channel_task():
            try:
                return await pool.get_channel()
            except Exception:
                return None

        # Run 5 concurrent requests with short timeout
        common_settings.rabbitmq_channel_wait_ms = 100
        tasks = [get_channel_task() for _ in range(5)]
        results = await asyncio.gather(*tasks)

        # Count successful channel acquisitions
        successful = [r for r in results if r is not None]

        # Should only have 2 successful acquisitions (client limit)
        assert len(successful) == 2

        # Verify the channel was used by exactly 2 clients
        channel_info = list(pool._all_channels.values())[0]
        assert channel_info.client_count == 2

    async def test_concurrent_get_admits_every_client_when_overflow_is_on(
        self, reinitialize_pool, channel_pool
    ):
        """
        The overflow twin of test_concurrent_get_respects_client_limit.

        The same 1-channel, limit-2 pool and the same 5 racers, but with the
        overflow band on none of them is refused: the three that arrive after
        the limit pack onto the only channel there is.
        """
        pool = await reinitialize_pool(
            channel_pool,
            rabbitmq_channel_client_limit=2,
            rabbitmq_channel_pool_min_size=1,
            rabbitmq_channel_pool_size=1,
            rabbitmq_channel_wait_ms=SHORT_WAIT_MS,
        )

        async def get_channel_task():
            try:
                return await pool.get_channel()
            except ChannelNotAvailableError:
                return None

        results = await asyncio.gather(*[get_channel_task() for _ in range(5)])

        assert all(result is not None for result in results)
        # noinspection PyProtectedMember
        assert list(pool._all_channels.values())[0].client_count == 5

    async def test_concurrent_overflow_packs_least_loaded_first(
        self, reinitialize_pool, channel_pool
    ):
        """
        Concurrent overflow still lands evenly, because selection is locked.

        Two already-full channels take four concurrent overflow acquisitions.
        Each one selects the least-loaded channel and increments it while
        holding the pool lock, so no two racers can both see the same channel
        as least loaded and pile onto it.
        """
        pool = await reinitialize_pool(
            channel_pool,
            rabbitmq_channel_client_limit=2,
            rabbitmq_channel_pool_min_size=2,
            rabbitmq_channel_pool_size=2,
            rabbitmq_channel_wait_ms=SHORT_WAIT_MS,
        )
        for _ in range(4):
            await pool.get_channel()

        await asyncio.gather(*[pool.get_channel() for _ in range(4)])

        # noinspection PyProtectedMember
        counts = sorted(info.client_count for info in pool._all_channels.values())
        assert counts == [4, 4]

    async def test_pool_expansion_under_load(
        self,
        reinitialize_pool,
        channel_pool,
        mock_connection_with_factory,
        channel_collector,
    ):
        """Test that pool expands under load."""
        pool = await reinitialize_pool(
            channel_pool,
            rabbitmq_channel_pool_min_size=2,
            rabbitmq_channel_pool_size=5,
        )

        # Get more channels than initial size
        await channel_collector(pool, 4)

        assert len(pool._all_channels) == 4

        # 2 initial ones + 2 new
        assert mock_connection_with_factory.channel.call_count == 4

    async def test_multiple_clients_per_channel_workflow(
        self, reinitialize_pool, channel_pool
    ):
        """Test workflow with multiple clients per channel when forced by pool size."""
        pool = await reinitialize_pool(
            channel_pool,
            rabbitmq_channel_client_limit=3,
            rabbitmq_channel_pool_min_size=1,
            rabbitmq_channel_pool_size=1,
        )

        # All requests must use the same channel since only 1 exists
        channel1 = await pool.get_channel()
        channel2 = await pool.get_channel()
        channel3 = await pool.get_channel()

        assert channel1 == channel2 == channel3

        # Return them one by one
        await pool.return_channel(channel1)
        await pool.return_channel(channel2)

        # Should still be in use
        stats = pool.pool_stats()
        assert stats["in_use_channel_count"] == 1

        # Return the last one
        await pool.return_channel(channel3)

        # Now should be available again
        stats = pool.pool_stats()
        assert stats["available_channel_count"] == 1
