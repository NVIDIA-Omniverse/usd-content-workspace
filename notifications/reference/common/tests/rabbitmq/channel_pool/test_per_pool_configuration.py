# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import pytest
import pytest_asyncio

from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import ChannelNotAvailableError
from tests.rabbitmq.channel_pool.conftest import SHORT_WAIT_MS


@pytest.mark.asyncio
class TestStrictPoolFixtures:
    """
    Prove the two strict pool fixtures while the module default is overflow on.

    These are fixture contracts, not admission behavior: each fixture has to
    hand back an initialized pool that still refuses past its limits even
    though reset_settings pins rabbitmq_channel_overflow_enabled to True. The
    strict admission tests that build on them assert the refusals in detail.
    """

    async def test_strict_configured_pool_is_initialized(self, strict_configured_pool):
        pool = await strict_configured_pool(pool_size=1, min_size=1, client_limit=1)

        assert pool.pool_stats()["initialized"] is True

    async def test_strict_configured_pool_refuses_past_its_limits(
        self, strict_configured_pool
    ):
        pool = await strict_configured_pool(
            pool_size=1, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        await pool.get_channel()

        with pytest.raises(ChannelNotAvailableError):
            await pool.get_channel()

    async def test_durable_configured_pool_is_initialized(
        self, durable_configured_pool
    ):
        pool = await durable_configured_pool(pool_size=1, min_size=1, client_limit=1)

        assert pool.pool_stats()["initialized"] is True

    async def test_durable_configured_pool_refuses_past_its_limits(
        self, durable_configured_pool
    ):
        """The durable pool stays one-tier with the non-durable global on."""
        common_settings.rabbitmq_channel_overflow_enabled = True
        pool = await durable_configured_pool(
            pool_size=1, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        await pool.get_channel()

        with pytest.raises(ChannelNotAvailableError):
            await pool.get_channel()


@pytest.mark.asyncio
class TestPerPoolConfiguration:
    """
    Test that a pool honors its own config instead of the process globals.

    Every value used here differs from the global pinned by reset_settings
    (pool size 25, min size 20, prefetch 500, wait 500 ms, client limit 1), so
    a test passes only if the pool read its own config.
    """

    async def test_creates_min_size_channels_from_the_instance_config(
        self, configured_pool, mock_connection_with_factory
    ):
        await configured_pool(min_size=3)

        assert mock_connection_with_factory.channel.call_count == 3

    async def test_reports_the_instance_min_size(self, configured_pool):
        pool = await configured_pool(min_size=3)

        assert pool.pool_stats()["min_pool_size"] == 3

    async def test_applies_the_instance_prefetch_count_to_new_channels(
        self, configured_pool
    ):
        pool = await configured_pool(min_size=1, prefetch_count=15)

        channel = await pool.get_channel()

        channel.set_qos.assert_called_with(prefetch_count=15)

    async def test_packs_clients_onto_one_channel_up_to_the_instance_limit(
        self, configured_pool
    ):
        pool = await configured_pool(pool_size=1, min_size=1, client_limit=4)

        channels = [await pool.get_channel() for _ in range(4)]

        assert channels.count(channels[0]) == 4

    async def test_counts_every_client_sharing_the_channel(self, configured_pool):
        pool = await configured_pool(pool_size=1, min_size=1, client_limit=4)

        for _ in range(4):
            await pool.get_channel()

        assert pool.pool_stats()["total_client_count"] == 4

    async def test_reports_the_instance_client_limit(self, configured_pool):
        pool = await configured_pool(pool_size=1, min_size=1, client_limit=4)

        assert pool.pool_stats()["channel_client_limit"] == 4

    async def test_raises_once_the_instance_client_limit_is_reached(
        self, strict_configured_pool
    ):
        """
        The instance client limit is a hard bound while overflow is off.

        Strictness source: the process-global overflow switch, which
        strict_configured_pool turns off. A durable config would work too but
        would change which globals the unset values fall back to, breaking this
        class's "every value differs from the global" premise. The
        overflow-enabled counterpart is asserted by TestOverflowAdmission.
        """
        pool = await strict_configured_pool(
            pool_size=1, min_size=1, client_limit=4, wait_ms=SHORT_WAIT_MS
        )
        for _ in range(4):
            await pool.get_channel()

        with pytest.raises(ChannelNotAvailableError):
            await pool.get_channel()

    async def test_creates_no_more_channels_than_the_instance_pool_size(
        self, configured_pool, mock_connection_with_factory
    ):
        pool = await configured_pool(
            pool_size=2, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )

        await pool.get_channel()
        await pool.get_channel()

        assert mock_connection_with_factory.channel.call_count == 2

    async def test_raises_once_the_instance_pool_size_is_exhausted(
        self, strict_configured_pool
    ):
        """
        The instance pool size is a hard bound while overflow is off.

        Strictness source: the process-global overflow switch, which
        strict_configured_pool turns off, for the same reason as
        test_raises_once_the_instance_client_limit_is_reached -- a durable
        config would move the fallbacks this class relies on.
        """
        pool = await strict_configured_pool(
            pool_size=2, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        await pool.get_channel()
        await pool.get_channel()

        with pytest.raises(ChannelNotAvailableError):
            await pool.get_channel()

    async def test_reports_the_instance_pool_size(self, configured_pool):
        pool = await configured_pool(pool_size=2, min_size=1)

        assert pool.pool_stats()["max_pool_size"] == 2

    async def test_instance_wait_expires_while_the_global_wait_is_still_running(
        self, strict_configured_pool
    ):
        """
        A short instance wait wins over a long global wait.

        Strictness source: the process-global overflow switch, off via
        strict_configured_pool. The blocking-wait tier is unreachable on an
        overflow-enabled pool -- overflow admits immediately whenever any open
        channel exists -- so there is deliberately no overflow twin of this
        test. It must not use a durable config either: the assertion compares
        the instance wait against rabbitmq_channel_wait_ms, and a durable
        config falls back to rabbitmq_durable_channel_wait_ms instead.
        """
        common_settings.rabbitmq_channel_wait_ms = 5000
        pool = await strict_configured_pool(
            pool_size=1, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        await pool.get_channel()

        start = asyncio.get_running_loop().time()
        with pytest.raises(ChannelNotAvailableError):
            await pool.get_channel()

        assert asyncio.get_running_loop().time() - start < 1.0

    async def test_instance_wait_outlives_a_shorter_global_wait(
        self, strict_configured_pool
    ):
        """
        A long instance wait wins over a 1 ms global wait.

        Strictness source: the process-global overflow switch, off via
        strict_configured_pool. Without it this test passes vacuously -- an
        overflow-enabled pool admits the pending checkout straight away, so the
        wait path it exists to exercise is never entered. Same reason as its
        sibling for not using a durable config: the comparison is against
        rabbitmq_channel_wait_ms.
        """
        common_settings.rabbitmq_channel_wait_ms = 1
        pool = await strict_configured_pool(
            pool_size=1, min_size=1, client_limit=1, wait_ms=500
        )
        held = await pool.get_channel()

        pending = asyncio.create_task(pool.get_channel())
        await asyncio.sleep(0.05)
        await pool.return_channel(held)

        assert await pending is held

    async def test_derives_max_client_capacity_from_the_instance_config(
        self, configured_pool
    ):
        pool = await configured_pool(pool_size=2, min_size=1, client_limit=4)

        assert pool.pool_stats()["max_client_capacity"] == 8


@pytest.mark.asyncio
class TestTwoPoolIsolation:
    """
    Test that two differently configured pools over one connection don't leak.

    This is the shape RabbitMQConnector builds: pool A is a durable pool and
    pool B a non-durable one, on the same connection, each with its own limits.
    Because the module pins the non-durable overflow global on, pool B is
    two-tier while pool A is strict by construction, so the pair also pins that
    the overflow band does not cross the pool boundary.
    """

    @pytest_asyncio.fixture
    async def exhausted_strict_pool(self, durable_configured_pool):
        """
        Pool A: a durable pool, one channel, one client, already taken.

        Strictness source: DurableChannelPoolConfig, which hard-overrides
        overflow_enabled to False. That holds while the process-global
        non-durable switch stays on (reset_settings pins it True), so pool B
        below is genuinely two-tier and the pair proves durable-stays-strict
        rather than mere pool-boundedness. Every value the sibling tests read
        is explicit here, so the durable globals never come into play.
        """
        pool = await durable_configured_pool(
            pool_size=1, min_size=1, client_limit=1, wait_ms=SHORT_WAIT_MS
        )
        await pool.get_channel()
        return pool

    @pytest_asyncio.fixture
    async def packing_pool(self, configured_pool):
        """Pool B: one channel shared by up to four clients."""
        return await configured_pool(
            pool_size=1, min_size=1, client_limit=4, wait_ms=SHORT_WAIT_MS
        )

    async def test_second_pool_packs_clients_while_the_first_is_exhausted(
        self, exhausted_strict_pool, packing_pool
    ):
        channels = [await packing_pool.get_channel() for _ in range(4)]

        assert channels.count(channels[0]) == 4

    async def test_first_pool_keeps_its_own_stricter_limit(
        self, exhausted_strict_pool, packing_pool
    ):
        """
        The durable pool refuses while the non-durable one is packing.

        Strictness source: DurableChannelPoolConfig on pool A -- the
        process-global overflow switch is on for this test, so a refusal here
        proves the durable pool ignores it.
        """
        await packing_pool.get_channel()

        with pytest.raises(ChannelNotAvailableError):
            await exhausted_strict_pool.get_channel()

    async def test_each_pool_reports_its_own_client_limit(
        self, exhausted_strict_pool, packing_pool
    ):
        limits = (
            exhausted_strict_pool.pool_stats()["channel_client_limit"],
            packing_pool.pool_stats()["channel_client_limit"],
        )

        assert limits == (1, 4)

    async def test_each_pool_reports_its_own_max_client_capacity(
        self, exhausted_strict_pool, packing_pool
    ):
        capacities = (
            exhausted_strict_pool.pool_stats()["max_client_capacity"],
            packing_pool.pool_stats()["max_client_capacity"],
        )

        assert capacities == (1, 4)

    async def test_each_pool_counts_only_its_own_channels(
        self, exhausted_strict_pool, packing_pool
    ):
        """Two channels exist on the connection, one owned by each pool."""
        counts = (
            exhausted_strict_pool.pool_stats()["total_channel_count"],
            packing_pool.pool_stats()["total_channel_count"],
        )

        assert counts == (1, 1)

    async def test_each_pool_counts_only_its_own_clients(
        self, exhausted_strict_pool, packing_pool
    ):
        await packing_pool.get_channel()
        await packing_pool.get_channel()

        counts = (
            exhausted_strict_pool.pool_stats()["total_client_count"],
            packing_pool.pool_stats()["total_client_count"],
        )

        assert counts == (1, 2)
