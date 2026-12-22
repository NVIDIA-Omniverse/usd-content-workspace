# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
import pytest_asyncio

from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import ChannelNotAvailableError
from tests.rabbitmq.channel_pool.conftest import SHORT_WAIT_MS


@pytest.mark.asyncio
class TestOverflowAdmission:
    """
    Test the overflow band: what a full overflow-enabled pool admits.

    reset_settings pins rabbitmq_channel_overflow_enabled on, so every pool
    configured_pool builds here is two-tier. Up to the point where every
    channel is open and carrying client_limit clients the limit is honored as
    written; past it the limit stops being a refusal and becomes a packing
    target, because a pinned gRPC stream cannot be rescued by autoscaling and
    has nowhere else to go. The negative arms use strict_configured_pool and
    durable_configured_pool to pin that the refusal is still exactly where it
    was wherever the band does not apply.

    Every pool built here carries wait_ms=SHORT_WAIT_MS, so an implementation
    that wrongly falls through to the blocking tier fails the test fast instead
    of hanging it. No test here waits on that tier deliberately.
    """

    @pytest_asyncio.fixture
    async def full_overflow_pool(self, configured_pool):
        """A one-channel pool already carrying its full client_limit of 2."""
        pool = await configured_pool(
            pool_size=1, min_size=1, client_limit=2, wait_ms=SHORT_WAIT_MS
        )
        for _ in range(2):
            await pool.get_channel()
        return pool

    @pytest_asyncio.fixture
    async def overflowed_pool(self, full_overflow_pool):
        """The same pool pushed one client into the band: 3 clients, limit 2."""
        await full_overflow_pool.get_channel()
        return full_overflow_pool

    @pytest_asyncio.fixture
    async def evenly_filled_pool(self, configured_pool):
        """Two channels, both open and both at the client_limit of 2."""
        pool = await configured_pool(
            pool_size=2, min_size=2, client_limit=2, wait_ms=SHORT_WAIT_MS
        )
        for _ in range(4):
            await pool.get_channel()
        return pool

    async def test_admits_past_the_client_limit_when_the_pool_is_full(
        self, full_overflow_pool
    ):
        """The headline overflow case: a full pool packs instead of refusing."""
        # noinspection PyProtectedMember
        filled_channel = next(iter(full_overflow_pool._all_channels))

        overflowed_channel = await full_overflow_pool.get_channel()

        assert overflowed_channel is filled_channel

    async def test_counts_the_overflow_client(self, full_overflow_pool):
        await full_overflow_pool.get_channel()

        assert full_overflow_pool.pool_stats()["total_client_count"] == 3

    async def test_reports_the_packing_target_unchanged_while_overflowed(
        self, full_overflow_pool
    ):
        """
        The feed behind the service's published capacity metrics, which the
        autoscaler and the service's capacity guard read.

        max_client_capacity stays pool_size * client_limit -- the soft
        threshold where the pool stops growing and starts packing -- while
        total_client_count is allowed to run past it. Reporting the in-use
        count as the new capacity instead would hide the band from the feed.
        """
        await full_overflow_pool.get_channel()

        stats = full_overflow_pool.pool_stats()
        assert (stats["max_client_capacity"], stats["total_client_count"]) == (2, 3)

    async def test_logs_the_overflow_admission(
        self, full_overflow_pool, pool_log_messages
    ):
        """Entering the band is only reconstructable from a timeline if logged."""
        await full_overflow_pool.get_channel()

        assert any(
            "admitting client past the channel client limit" in message
            for message in pool_log_messages()
        )

    async def test_creates_a_new_channel_instead_of_overflowing_while_the_pool_can_grow(
        self, configured_pool
    ):
        """
        Overflow sits behind the growth tier, so growth always wins.

        The first checkout puts channel A at its client_limit of 1 while the
        pool may still open a second channel, so the second checkout has to
        grow rather than pack onto A. Fails if the overflow scan is placed
        ahead of the growth tier without a fullness re-check.
        """
        pool = await configured_pool(
            pool_size=2, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        first_channel = await pool.get_channel()

        second_channel = await pool.get_channel()

        assert second_channel is not first_channel
        # noinspection PyProtectedMember
        assert pool._all_channels[first_channel].client_count == 1

    async def test_opens_every_channel_the_pool_is_allowed_before_overflowing(
        self, configured_pool, mock_connection_with_factory
    ):
        """
        The pool_size arm of the same ordering: growth is exhausted first.

        Three checkouts on a pool_size of 3 with a client_limit of 1 must open
        three distinct channels; only the fourth, with nowhere left to grow,
        may pack onto one of them.
        """
        pool = await configured_pool(
            pool_size=3, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        channels = [await pool.get_channel() for _ in range(3)]
        assert mock_connection_with_factory.channel.call_count == 3
        assert len(set(channels)) == 3

        overflowed_channel = await pool.get_channel()

        assert mock_connection_with_factory.channel.call_count == 3
        assert overflowed_channel in channels

    async def test_packs_the_overflow_client_onto_the_least_loaded_channel(
        self, evenly_filled_pool
    ):
        """A first-match overflow scan would leave [2, 4] rather than [3, 3]."""
        await evenly_filled_pool.get_channel()
        await evenly_filled_pool.get_channel()

        # noinspection PyProtectedMember
        counts = sorted(
            info.client_count for info in evenly_filled_pool._all_channels.values()
        )
        assert counts == [3, 3]

    async def test_the_second_overflow_client_does_not_pile_onto_the_first_channel(
        self, evenly_filled_pool
    ):
        first_overflow = await evenly_filled_pool.get_channel()

        second_overflow = await evenly_filled_pool.get_channel()

        assert second_overflow is not first_overflow

    async def test_raises_when_overflow_is_disabled_and_the_pool_is_full(
        self, strict_configured_pool
    ):
        """The same full-pool state still refuses with the global switched off."""
        pool = await strict_configured_pool(
            pool_size=1, min_size=1, client_limit=2, wait_ms=SHORT_WAIT_MS
        )
        for _ in range(2):
            await pool.get_channel()

        with pytest.raises(ChannelNotAvailableError):
            await pool.get_channel()

    async def test_durable_config_pool_raises_when_full_even_with_the_global_on(
        self, durable_configured_pool
    ):
        """The durable-stays-strict contract Tasks 2 and 5 assert against."""
        common_settings.rabbitmq_channel_overflow_enabled = True
        pool = await durable_configured_pool(
            pool_size=1, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        await pool.get_channel()

        with pytest.raises(ChannelNotAvailableError):
            await pool.get_channel()

    async def test_does_not_hand_out_a_closed_channel_when_overflowing(
        self, configured_pool
    ):
        """
        The overflow scan drops the limit predicate, not the is-open one.

        The channel is closed while still checked out, so it never passes back
        through the queue where closed channels are reaped; the scan's own
        is_closed check is the only thing between the caller and a dead
        channel. With no open channel left to pack onto, the pool refuses.
        """
        pool = await configured_pool(
            pool_size=1, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        channel = await pool.get_channel()
        # noinspection PyPropertyAccess
        channel.is_closed = True

        with pytest.raises(ChannelNotAvailableError):
            await pool.get_channel()

    async def test_raises_on_a_zero_sized_pool_even_with_overflow_on(
        self, configured_pool
    ):
        """Overflow needs an open channel to pack onto; this pool has none."""
        pool = await configured_pool(pool_size=0, min_size=0, wait_ms=SHORT_WAIT_MS)

        with pytest.raises(ChannelNotAvailableError):
            await pool.get_channel()

    async def test_an_overflowed_channel_becomes_available_once_every_client_returns(
        self, overflowed_pool
    ):
        """
        Overflow must not strand capacity in the return path.

        return_channel requeues only at 0 clients, and the three returns here
        cross the client_limit boundary on the way down, so a channel that was
        pushed past the limit still has to come back exactly once.
        """
        # noinspection PyProtectedMember
        channel = next(iter(overflowed_pool._all_channels))
        for _ in range(3):
            await overflowed_pool.return_channel(channel)

        assert overflowed_pool.pool_stats()["available_channel_count"] == 1

    async def test_an_overflowed_channel_is_not_requeued_while_clients_remain(
        self, overflowed_pool
    ):
        """Dropping back to the limit is not the same as being free."""
        # noinspection PyProtectedMember
        channel = next(iter(overflowed_pool._all_channels))

        await overflowed_pool.return_channel(channel)

        assert overflowed_pool.pool_stats()["available_channel_count"] == 0
