# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock

import aio_pika
import pytest
import pytest_asyncio

from notification_common.config.common_settings import common_settings
from notification_common.rabbitmq import rabbitmq_connector
from notification_common.rabbitmq.channel_pool import DurableChannelPoolConfig
from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector

# A pool size no shipped default equals, so a config that follows it can only
# have picked it up from the global that was changed.
SENTINEL_POOL_SIZE = 4242

# Every common_settings value the per-pool configs read. A test that changes
# any of them goes through preserve_channel_settings.
CHANNEL_SETTING_NAMES = [
    "rabbitmq_channel_pool_size",
    "rabbitmq_channel_pool_min_size",
    "rabbitmq_channel_prefetch_count",
    "rabbitmq_channel_wait_ms",
    "rabbitmq_channel_client_limit",
    "rabbitmq_channel_overflow_enabled",
    "rabbitmq_durable_channel_pool_size",
    "rabbitmq_durable_channel_pool_min_size",
    "rabbitmq_durable_channel_prefetch_count",
    "rabbitmq_durable_channel_wait_ms",
    "rabbitmq_durable_channel_client_limit",
]


@pytest.fixture
def preserve_channel_settings():
    """
    Restore every channel-pool setting a test changes.

    Deliberately not autouse: the tests that assert the shipped defaults must
    see the real process-global values, not a fixture's substitutes.
    """
    original_values = {
        name: getattr(common_settings, name) for name in CHANNEL_SETTING_NAMES
    }

    yield

    for name, value in original_values.items():
        setattr(common_settings, name, value)


@pytest.mark.asyncio
class TestConnection:
    @pytest.fixture(autouse=True)
    def setup_connection(self, rabbitmq, mock_conn):
        rabbitmq._connection = mock_conn
        mock_conn.is_closed = False

    async def test_returns_the_connection(self, rabbitmq, mock_conn):
        rabbitmq._connection = mock_conn
        assert await rabbitmq.connection() == mock_conn

    async def test_doesnt_reconnect(self, rabbitmq, mocker):
        spy = mocker.spy(rabbitmq, "connect")
        await rabbitmq.connection()
        spy.assert_not_called()

    class TestWhenConnIsClosed:
        @pytest.fixture(autouse=True)
        def close_connection(self, rabbitmq):
            rabbitmq._connection.is_closed = True

        async def test_returns_a_new_connection(self, rabbitmq, mocker):
            new_conn = AsyncMock()
            mocker.patch.object(aio_pika, "connect_robust", return_value=new_conn)
            assert await rabbitmq.connection() == new_conn

        async def test_it_reconnects(self, rabbitmq, mocker):
            spy = mocker.patch.object(rabbitmq, "connect")
            await rabbitmq.connection()
            spy.assert_called_once()


@pytest.mark.asyncio
class TestConnect:
    @pytest.fixture
    def first_pool(self):
        """The instance the patched ChannelPool hands out on its 1st call."""
        return AsyncMock()

    @pytest.fixture
    def second_pool(self):
        """The instance the patched ChannelPool hands out on its 2nd call."""
        return AsyncMock()

    @pytest.fixture
    def mock_pool_class(self, mocker, first_pool, second_pool):
        """
        Patch ChannelPool where connect() looks it up, handing out two
        distinguishable instances in construction order.
        """
        pool_class = mocker.patch.object(rabbitmq_connector, "ChannelPool")
        pool_class.side_effect = [first_pool, second_pool]
        return pool_class

    async def test_creates_connection(self, rabbitmq, mock_conn):
        assert rabbitmq._connection is None
        await rabbitmq.connect()
        assert rabbitmq._connection == mock_conn

    async def test_creates_two_channel_pools(self, rabbitmq, mock_pool_class):
        await rabbitmq.connect()

        assert mock_pool_class.call_count == 2

    async def test_creates_both_pools_on_the_same_connection(
        self, rabbitmq, mock_pool_class
    ):
        await rabbitmq.connect()

        connections = [call.args[0] for call in mock_pool_class.call_args_list]
        assert connections == [rabbitmq._connection, rabbitmq._connection]

    async def test_stores_the_non_durable_pool(
        self, rabbitmq, mock_pool_class, first_pool
    ):
        await rabbitmq.connect()

        assert rabbitmq._channel_pool is first_pool

    async def test_stores_the_durable_pool(
        self, rabbitmq, mock_pool_class, second_pool
    ):
        await rabbitmq.connect()

        assert rabbitmq._durable_channel_pool is second_pool

    async def test_the_two_pools_are_different_objects(self, rabbitmq, mock_pool_class):
        await rabbitmq.connect()

        assert rabbitmq._channel_pool is not rabbitmq._durable_channel_pool

    async def test_initializes_the_non_durable_pool(
        self, rabbitmq, mock_pool_class, first_pool
    ):
        await rabbitmq.connect()

        # An uninitialized pool silently skips its min-size pre-creation.
        first_pool.initialize.assert_awaited_once()

    async def test_initializes_the_durable_pool(
        self, rabbitmq, mock_pool_class, second_pool
    ):
        await rabbitmq.connect()

        second_pool.initialize.assert_awaited_once()

    async def test_constructs_the_non_durable_pool_without_a_config(
        self, rabbitmq, mock_pool_class
    ):
        await rabbitmq.connect()

        # The absence of a config argument IS the compatibility proof: the
        # non-durable pool keeps following the process-global settings. Only
        # the log-label name keyword rides along.
        non_durable_call = mock_pool_class.call_args_list[0]
        assert non_durable_call.args == (rabbitmq._connection,)
        assert set(non_durable_call.kwargs) == {"name"}

    async def test_constructs_the_durable_pool_with_a_durable_config(
        self, rabbitmq, mock_pool_class
    ):
        await rabbitmq.connect()

        durable_call = mock_pool_class.call_args_list[1]
        assert isinstance(durable_call.args[1], DurableChannelPoolConfig)

    async def test_names_each_pool_after_its_stats_key(self, rabbitmq, mock_pool_class):
        await rabbitmq.connect()

        # The log label and the pool_stats_by_pool() key are the same string,
        # so a stats reading and an incident timeline name the same pool the
        # same way.
        names = [call.kwargs["name"] for call in mock_pool_class.call_args_list]
        assert names == [
            RabbitMQConnector.NON_DURABLE_POOL_NAME,
            RabbitMQConnector.DURABLE_POOL_NAME,
        ]

    async def test_calls_declare_exchange(self, rabbitmq, mocker):
        spy = mocker.spy(rabbitmq, "declare_exchange")
        await rabbitmq.connect()
        spy.assert_called_once_with()

    class TestPoolConfiguration:
        """
        The limits the two real pools end up with. No class patch here: the
        configs are read back through the real ChannelPool.config property.
        """

        @pytest_asyncio.fixture
        async def connected(self, rabbitmq):
            """A connector holding its two real, initialized pools."""
            await rabbitmq.connect()
            return rabbitmq

        @pytest_asyncio.fixture
        async def connected_after_global_change(
            self, rabbitmq, preserve_channel_settings
        ):
            """
            The same, connected with a non-durable global changed first.

            The value equals no shipped default, so a config carrying it can
            only have followed the global that was changed.
            """
            common_settings.rabbitmq_channel_pool_size = SENTINEL_POOL_SIZE
            await rabbitmq.connect()
            return rabbitmq

        async def test_non_durable_pool_follows_the_non_durable_globals(
            self, connected
        ):
            config = connected._channel_pool.config
            assert (
                config.pool_size,
                config.min_size,
                config.client_limit,
                config.prefetch_count,
                config.wait_ms,
            ) == (
                common_settings.rabbitmq_channel_pool_size,
                common_settings.rabbitmq_channel_pool_min_size,
                common_settings.rabbitmq_channel_client_limit,
                common_settings.rabbitmq_channel_prefetch_count,
                common_settings.rabbitmq_channel_wait_ms,
            )

        async def test_durable_pool_follows_the_durable_globals(self, connected):
            config = connected._durable_channel_pool.config
            assert (
                config.pool_size,
                config.min_size,
                config.client_limit,
                config.prefetch_count,
                config.wait_ms,
            ) == (
                common_settings.rabbitmq_durable_channel_pool_size,
                common_settings.rabbitmq_durable_channel_pool_min_size,
                common_settings.rabbitmq_durable_channel_client_limit,
                common_settings.rabbitmq_durable_channel_prefetch_count,
                common_settings.rabbitmq_durable_channel_wait_ms,
            )

        async def test_durable_checkouts_are_exclusive(self, connected):
            assert connected._durable_channel_pool.config.client_limit == 1

        async def test_non_durable_pool_follows_a_changed_global(
            self, connected_after_global_change
        ):
            config = connected_after_global_change._channel_pool.config
            assert config.pool_size == SENTINEL_POOL_SIZE

        async def test_durable_pool_ignores_a_changed_non_durable_global(
            self, connected_after_global_change
        ):
            config = connected_after_global_change._durable_channel_pool.config
            assert config.pool_size == (
                common_settings.rabbitmq_durable_channel_pool_size
            )

    class TestWhenAlreadyConnected:
        @pytest.fixture(autouse=True)
        def connect(self, mock_conn, rabbitmq):
            rabbitmq._connection = mock_conn
            rabbitmq._channel_pool = AsyncMock()
            rabbitmq._durable_channel_pool = AsyncMock()

            rabbitmq._connection.is_closed = False

        async def test_doesnt_create_connection(self, rabbitmq, mocker):
            spy = mocker.patch.object(aio_pika, "connect_robust")
            await rabbitmq.connect()
            spy.assert_not_called()

        async def test_doesnt_create_channel_pool(self, rabbitmq, mock_pool_class):
            await rabbitmq.connect()

            mock_pool_class.assert_not_called()

        async def test_keeps_the_non_durable_pool(self, rabbitmq, mock_pool_class):
            existing_pool = rabbitmq._channel_pool

            await rabbitmq.connect()

            assert rabbitmq._channel_pool is existing_pool

        async def test_keeps_the_durable_pool(self, rabbitmq, mock_pool_class):
            existing_pool = rabbitmq._durable_channel_pool

            await rabbitmq.connect()

            assert rabbitmq._durable_channel_pool is existing_pool

    class TestWhenOnlyTheNonDurablePoolExists:
        """
        A connector left holding one of the two pools converges on the next
        connect() instead of keeping the missing pool missing.
        """

        @pytest.fixture(autouse=True)
        def partial_state(self, mock_conn, rabbitmq):
            rabbitmq._connection = mock_conn
            rabbitmq._connection.is_closed = False
            rabbitmq._channel_pool = AsyncMock()
            rabbitmq._durable_channel_pool = None

        async def test_creates_exactly_one_pool(self, rabbitmq, mock_pool_class):
            await rabbitmq.connect()

            assert mock_pool_class.call_count == 1

        async def test_assigns_the_new_pool_to_the_durable_attribute(
            self, rabbitmq, mock_pool_class, first_pool
        ):
            await rabbitmq.connect()

            assert rabbitmq._durable_channel_pool is first_pool

        async def test_keeps_the_existing_non_durable_pool(
            self, rabbitmq, mock_pool_class
        ):
            existing_pool = rabbitmq._channel_pool

            await rabbitmq.connect()

            assert rabbitmq._channel_pool is existing_pool

    class TestWhenOnlyTheDurablePoolExists:
        @pytest.fixture(autouse=True)
        def partial_state(self, mock_conn, rabbitmq):
            rabbitmq._connection = mock_conn
            rabbitmq._connection.is_closed = False
            rabbitmq._channel_pool = None
            rabbitmq._durable_channel_pool = AsyncMock()

        async def test_creates_exactly_one_pool(self, rabbitmq, mock_pool_class):
            await rabbitmq.connect()

            assert mock_pool_class.call_count == 1

        async def test_assigns_the_new_pool_to_the_non_durable_attribute(
            self, rabbitmq, mock_pool_class, first_pool
        ):
            await rabbitmq.connect()

            assert rabbitmq._channel_pool is first_pool

        async def test_keeps_the_existing_durable_pool(self, rabbitmq, mock_pool_class):
            existing_pool = rabbitmq._durable_channel_pool

            await rabbitmq.connect()

            assert rabbitmq._durable_channel_pool is existing_pool


@pytest.mark.asyncio
class TestClose:
    @pytest.fixture(autouse=True)
    def setup_rabbitmq(self, rabbitmq, mock_conn):
        mock_conn.is_closed = False
        rabbitmq._connection = mock_conn

        rabbitmq._channel_pool = AsyncMock()
        rabbitmq._durable_channel_pool = AsyncMock()

    async def test_closes_connection(self, rabbitmq):
        await rabbitmq.close()
        # noinspection PyUnresolvedReferences
        rabbitmq._connection.close.assert_called_once()

    async def test_closes_channel_pool(self, rabbitmq):
        # Need to ensure there's a pool to close
        mock_pool = AsyncMock()
        rabbitmq._channel_pool = mock_pool

        await rabbitmq.close()
        mock_pool.close_all.assert_called_once()

    async def test_closes_durable_channel_pool(self, rabbitmq):
        mock_pool = AsyncMock()
        rabbitmq._durable_channel_pool = mock_pool

        await rabbitmq.close()
        mock_pool.close_all.assert_called_once()

    async def test_clears_channel_pool_reference(self, rabbitmq):
        await rabbitmq.close()
        assert rabbitmq._channel_pool is None

    async def test_clears_durable_channel_pool_reference(self, rabbitmq):
        await rabbitmq.close()
        assert rabbitmq._durable_channel_pool is None

    async def test_doesnt_error_when_called_twice(self, rabbitmq):
        await rabbitmq.close()

        # Both pools are already None on the second pass; should not raise.
        await rabbitmq.close()

    class TestWhenAlreadyClosed:
        @pytest.fixture(autouse=True)
        def close(self, rabbitmq, mock_conn):
            mock_conn.is_closed = True

        async def test_doesnt_close_connection(self, rabbitmq):
            await rabbitmq.close()
            # noinspection PyUnresolvedReferences
            rabbitmq._connection.close.assert_not_called()

    class TestWhenNoChannelPool:
        @pytest.fixture(autouse=True)
        def no_pool(self, rabbitmq):
            rabbitmq._channel_pool = None

        async def test_doesnt_error_on_missing_pool(self, rabbitmq):
            # Should not raise exception
            await rabbitmq.close()

        async def test_still_closes_the_durable_pool(self, rabbitmq):
            durable_pool = rabbitmq._durable_channel_pool

            await rabbitmq.close()

            durable_pool.close_all.assert_called_once()

    class TestWhenNoDurableChannelPool:
        @pytest.fixture(autouse=True)
        def no_durable_pool(self, rabbitmq):
            rabbitmq._durable_channel_pool = None

        async def test_doesnt_error_on_missing_pool(self, rabbitmq):
            # Should not raise exception
            await rabbitmq.close()

        async def test_still_closes_the_non_durable_pool(self, rabbitmq):
            non_durable_pool = rabbitmq._channel_pool

            await rabbitmq.close()

            non_durable_pool.close_all.assert_called_once()

    class TestWhenNoPoolsAtAll:
        @pytest.fixture(autouse=True)
        def no_pools(self, rabbitmq):
            rabbitmq._channel_pool = None
            rabbitmq._durable_channel_pool = None

        async def test_doesnt_error_on_missing_pools(self, rabbitmq):
            # Should not raise exception
            await rabbitmq.close()

        async def test_still_closes_the_connection(self, rabbitmq):
            await rabbitmq.close()

            # noinspection PyUnresolvedReferences
            rabbitmq._connection.close.assert_called_once()


class TestPrepareToShutdown:
    @pytest.fixture(autouse=True)
    def reset(self, rabbitmq, mock_conn, mock_chan):
        rabbitmq.closing = False
        yield
        rabbitmq.closing = False

    def test_sets_closing_to_true(self, rabbitmq):
        assert rabbitmq.closing is False
        rabbitmq.prepare_to_shutdown()
        assert rabbitmq.closing is True
