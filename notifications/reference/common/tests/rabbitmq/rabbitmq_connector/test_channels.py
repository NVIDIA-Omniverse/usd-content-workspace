# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from notification_common.rabbitmq.channel_pool import (
    ChannelPool,
    ChannelPoolConfig,
)
from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector


@pytest.fixture
def small_pool_config():
    """A cheap two-channel pool config, so pool stats are easy to read."""
    return ChannelPoolConfig(pool_size=2, min_size=1, client_limit=1)


@pytest.mark.asyncio
class TestGetChannel:
    @pytest.fixture(autouse=True)
    def setup_pool(self, rabbitmq, mock_conn):
        rabbitmq._connection = mock_conn
        mock_conn.is_closed = False

        # Mock ChannelPool. Both pools are set, and to distinct mocks, so
        # which pool a channel came from is provable rather than assumed.
        rabbitmq._channel_pool = AsyncMock()
        rabbitmq._durable_channel_pool = AsyncMock()

    async def test_yields_channel_from_pool(self, rabbitmq, mock_chan):
        rabbitmq._channel_pool.get_channel.return_value = "test-channel"

        async with rabbitmq.get_channel() as channel:
            assert channel == "test-channel"

    async def test_returns_channel_to_pool_after_use(self, rabbitmq, mock_chan):
        rabbitmq._channel_pool.get_channel.return_value = mock_chan

        async with rabbitmq.get_channel():
            pass  # Use the channel

        # noinspection PyUnresolvedReferences
        rabbitmq._channel_pool.return_channel.assert_called_once_with(mock_chan)

    async def test_reconnects_if_connection_closed(
        self, rabbitmq, mock_chan, mock_conn, mocker
    ):
        mock_conn.is_closed = True
        spy = mocker.patch.object(rabbitmq, "connect")
        rabbitmq._channel_pool.get_channel.return_value = mock_chan

        async with rabbitmq.get_channel():
            pass

        spy.assert_called_once()

    async def test_reconnects_if_no_connection(self, rabbitmq, mock_chan, mocker):
        rabbitmq._connection = None
        spy = mocker.patch.object(rabbitmq, "connect")
        rabbitmq._channel_pool.get_channel.return_value = mock_chan

        async with rabbitmq.get_channel():
            pass

        spy.assert_called_once()

    async def test_yields_the_non_durable_pools_channel(self, rabbitmq):
        rabbitmq._channel_pool.get_channel.return_value = "non-durable-channel"
        rabbitmq._durable_channel_pool.get_channel.return_value = "durable-channel"

        async with rabbitmq.get_channel() as channel:
            assert channel == "non-durable-channel"

    async def test_doesnt_acquire_from_the_durable_pool(self, rabbitmq, mock_chan):
        rabbitmq._channel_pool.get_channel.return_value = mock_chan

        async with rabbitmq.get_channel():
            pass

        # noinspection PyUnresolvedReferences
        rabbitmq._durable_channel_pool.get_channel.assert_not_called()

    class TestWhenExceptionOccurs:
        async def test_still_returns_channel_to_pool(self, rabbitmq, mock_chan):
            rabbitmq._channel_pool.get_channel.return_value = mock_chan

            with pytest.raises(ValueError):
                async with rabbitmq.get_channel():
                    raise ValueError("Test exception")

            # noinspection PyUnreachableCode,PyUnresolvedReferences
            rabbitmq._channel_pool.return_channel.assert_called_once_with(mock_chan)

    class TestWhenDurablePoolRequested:
        """
        The durable opt-in acquires from the durable pool. The return is
        offered to every pool and lands by ownership (proven on real pools in
        TestReturnChannel), so these assert the owning pool saw the channel.
        """

        async def test_yields_the_durable_pools_channel(self, rabbitmq):
            rabbitmq._channel_pool.get_channel.return_value = "non-durable-channel"
            rabbitmq._durable_channel_pool.get_channel.return_value = "durable-channel"

            async with rabbitmq.get_channel(durable_pool=True) as channel:
                assert channel == "durable-channel"

        async def test_doesnt_acquire_from_the_non_durable_pool(
            self, rabbitmq, mock_chan
        ):
            rabbitmq._durable_channel_pool.get_channel.return_value = mock_chan

            async with rabbitmq.get_channel(durable_pool=True):
                pass

            # noinspection PyUnresolvedReferences
            rabbitmq._channel_pool.get_channel.assert_not_called()

        async def test_returns_channel_to_durable_pool_after_use(
            self, rabbitmq, mock_chan
        ):
            rabbitmq._durable_channel_pool.get_channel.return_value = mock_chan

            async with rabbitmq.get_channel(durable_pool=True):
                pass  # Use the channel

            # noinspection PyUnresolvedReferences
            rabbitmq._durable_channel_pool.return_channel.assert_called_once_with(
                mock_chan
            )

        async def test_returns_channel_to_durable_pool_on_exception(
            self, rabbitmq, mock_chan
        ):
            rabbitmq._durable_channel_pool.get_channel.return_value = mock_chan

            with pytest.raises(ValueError):
                async with rabbitmq.get_channel(durable_pool=True):
                    raise ValueError("Test exception")

            # noinspection PyUnreachableCode,PyUnresolvedReferences
            rabbitmq._durable_channel_pool.return_channel.assert_called_once_with(
                mock_chan
            )

        async def test_reconnects_if_connection_closed(
            self, rabbitmq, mock_chan, mock_conn, mocker
        ):
            mock_conn.is_closed = True
            spy = mocker.patch.object(rabbitmq, "connect")
            rabbitmq._durable_channel_pool.get_channel.return_value = mock_chan

            async with rabbitmq.get_channel(durable_pool=True):
                pass

            spy.assert_called_once()

        async def test_reconnects_if_no_connection(self, rabbitmq, mock_chan, mocker):
            rabbitmq._connection = None
            spy = mocker.patch.object(rabbitmq, "connect")
            rabbitmq._durable_channel_pool.get_channel.return_value = mock_chan

            async with rabbitmq.get_channel(durable_pool=True):
                pass

            spy.assert_called_once()


@pytest.mark.asyncio
class TestGetChannelDirect:
    @pytest.fixture(autouse=True)
    def setup_pool(self, rabbitmq, mock_conn):
        rabbitmq._connection = mock_conn
        mock_conn.is_closed = False

        # Mock ChannelPool. Both pools are set, and to distinct mocks, so
        # which pool a channel came from is provable rather than assumed.
        rabbitmq._channel_pool = AsyncMock()
        rabbitmq._durable_channel_pool = AsyncMock()

    async def test_returns_channel_from_pool(self, rabbitmq, mock_chan):
        rabbitmq._channel_pool.get_channel.return_value = "test-channel"

        result = await rabbitmq.get_channel_direct()

        assert result == "test-channel"
        # noinspection PyUnresolvedReferences
        rabbitmq._channel_pool.get_channel.assert_called_once()

    async def test_returns_the_non_durable_pools_channel(self, rabbitmq):
        rabbitmq._channel_pool.get_channel.return_value = "non-durable-channel"
        rabbitmq._durable_channel_pool.get_channel.return_value = "durable-channel"

        result = await rabbitmq.get_channel_direct()

        assert result == "non-durable-channel"

    async def test_doesnt_acquire_from_the_durable_pool(self, rabbitmq, mock_chan):
        rabbitmq._channel_pool.get_channel.return_value = mock_chan

        await rabbitmq.get_channel_direct()

        # noinspection PyUnresolvedReferences
        rabbitmq._durable_channel_pool.get_channel.assert_not_called()

    async def test_reconnects_if_connection_closed(
        self, rabbitmq, mock_chan, mock_conn, mocker
    ):
        mock_conn.is_closed = True
        spy = mocker.patch.object(rabbitmq, "connect")
        rabbitmq._channel_pool.get_channel.return_value = mock_chan

        result = await rabbitmq.get_channel_direct()

        spy.assert_called_once()
        assert result == mock_chan

    async def test_reconnects_if_no_connection(self, rabbitmq, mock_chan, mocker):
        rabbitmq._connection = None
        spy = mocker.patch.object(rabbitmq, "connect")
        rabbitmq._channel_pool.get_channel.return_value = mock_chan

        result = await rabbitmq.get_channel_direct()

        spy.assert_called_once()
        assert result == mock_chan

    class TestWhenDurablePoolRequested:
        async def test_returns_the_durable_pools_channel(self, rabbitmq):
            rabbitmq._channel_pool.get_channel.return_value = "non-durable-channel"
            rabbitmq._durable_channel_pool.get_channel.return_value = "durable-channel"

            result = await rabbitmq.get_channel_direct(durable_pool=True)

            assert result == "durable-channel"

        async def test_doesnt_acquire_from_the_non_durable_pool(
            self, rabbitmq, mock_chan
        ):
            rabbitmq._durable_channel_pool.get_channel.return_value = mock_chan

            await rabbitmq.get_channel_direct(durable_pool=True)

            # noinspection PyUnresolvedReferences
            rabbitmq._channel_pool.get_channel.assert_not_called()

        async def test_reconnects_if_connection_closed(
            self, rabbitmq, mock_chan, mock_conn, mocker
        ):
            mock_conn.is_closed = True
            spy = mocker.patch.object(rabbitmq, "connect")
            rabbitmq._durable_channel_pool.get_channel.return_value = mock_chan

            result = await rabbitmq.get_channel_direct(durable_pool=True)

            spy.assert_called_once()
            assert result == mock_chan

        async def test_reconnects_if_no_connection(self, rabbitmq, mock_chan, mocker):
            rabbitmq._connection = None
            spy = mocker.patch.object(rabbitmq, "connect")
            rabbitmq._durable_channel_pool.get_channel.return_value = mock_chan

            result = await rabbitmq.get_channel_direct(durable_pool=True)

            spy.assert_called_once()
            assert result == mock_chan


@pytest.mark.asyncio
class TestReturnChannel:
    @pytest.fixture(autouse=True)
    def setup_pool(self, rabbitmq, mock_conn):
        rabbitmq._connection = mock_conn
        mock_conn.is_closed = False

        # Mock ChannelPool. Both pools are set, and to distinct mocks, so a
        # return can be asserted positively against the owning pool.
        rabbitmq._channel_pool = AsyncMock()
        rabbitmq._durable_channel_pool = AsyncMock()

    async def test_returns_channel_to_pool(self, rabbitmq, mock_chan):
        await rabbitmq.return_channel(mock_chan)

        # noinspection PyUnresolvedReferences
        rabbitmq._channel_pool.return_channel.assert_called_once_with(mock_chan)

    async def test_offers_the_channel_to_the_durable_pool_too(
        self, rabbitmq, mock_chan
    ):
        # Every pool is offered the channel; the one that owns it keeps it and
        # the other ignores it, so the caller never restates where it borrowed.
        await rabbitmq.return_channel(mock_chan)

        # noinspection PyUnresolvedReferences
        rabbitmq._durable_channel_pool.return_channel.assert_called_once_with(mock_chan)

    async def test_handles_no_channel_pool(self, rabbitmq, mock_chan):
        rabbitmq._channel_pool = None

        # Should not raise exception
        await rabbitmq.return_channel(mock_chan)

    async def test_handles_no_durable_channel_pool(self, rabbitmq, mock_chan):
        rabbitmq._durable_channel_pool = None

        # Should not raise exception
        await rabbitmq.return_channel(mock_chan)

    async def test_handles_no_pools_at_all(self, rabbitmq, mock_chan):
        rabbitmq._channel_pool = None
        rabbitmq._durable_channel_pool = None

        # Should not raise exception
        await rabbitmq.return_channel(mock_chan)

    class TestWithRealPools:
        """
        Ownership dispatch, proven on two real ChannelPools over one
        connection: a channel returned through the connector lands back in
        the pool that handed it out, and never in the other one.
        """

        @pytest_asyncio.fixture(autouse=True)
        async def real_pools(
            self, rabbitmq, mock_connection_with_factory, small_pool_config
        ):
            non_durable = ChannelPool(
                mock_connection_with_factory,
                small_pool_config,
                name=RabbitMQConnector.NON_DURABLE_POOL_NAME,
            )
            durable = ChannelPool(
                mock_connection_with_factory,
                small_pool_config,
                name=RabbitMQConnector.DURABLE_POOL_NAME,
            )
            await non_durable.initialize()
            await durable.initialize()

            rabbitmq._channel_pool = non_durable
            rabbitmq._durable_channel_pool = durable

        @pytest_asyncio.fixture
        async def busy_pools(self, rabbitmq):
            """
            One channel checked out of each pool.

            Both pools hold a client, so a return credited to the wrong pool
            moves stats that must not move, rather than moving nothing.
            """
            non_durable_channel = await rabbitmq._channel_pool.get_channel()
            durable_channel = await rabbitmq._durable_channel_pool.get_channel()
            return non_durable_channel, durable_channel

        @pytest.fixture
        def non_durable_channel(self, busy_pools):
            return busy_pools[0]

        @pytest.fixture
        def durable_channel(self, busy_pools):
            return busy_pools[1]

        async def test_non_durable_channel_frees_its_client_slot(
            self, rabbitmq, non_durable_channel
        ):
            await rabbitmq.return_channel(non_durable_channel)

            assert rabbitmq._channel_pool.pool_stats()["total_client_count"] == 0

        async def test_non_durable_channel_becomes_available_again(
            self, rabbitmq, non_durable_channel
        ):
            checked_out = rabbitmq._channel_pool.pool_stats()["available_channel_count"]

            await rabbitmq.return_channel(non_durable_channel)

            returned = rabbitmq._channel_pool.pool_stats()["available_channel_count"]
            assert returned == checked_out + 1

        async def test_non_durable_return_leaves_the_durable_pool_alone(
            self, rabbitmq, non_durable_channel
        ):
            before = rabbitmq._durable_channel_pool.pool_stats()

            await rabbitmq.return_channel(non_durable_channel)

            assert rabbitmq._durable_channel_pool.pool_stats() == before

        async def test_durable_channel_frees_its_client_slot(
            self, rabbitmq, durable_channel
        ):
            await rabbitmq.return_channel(durable_channel)

            durable_stats = rabbitmq._durable_channel_pool.pool_stats()
            assert durable_stats["total_client_count"] == 0

        async def test_durable_channel_becomes_available_again(
            self, rabbitmq, durable_channel
        ):
            checked_out = rabbitmq._durable_channel_pool.pool_stats()[
                "available_channel_count"
            ]

            await rabbitmq.return_channel(durable_channel)

            returned = rabbitmq._durable_channel_pool.pool_stats()[
                "available_channel_count"
            ]
            assert returned == checked_out + 1

        async def test_durable_return_leaves_the_non_durable_pool_alone(
            self, rabbitmq, durable_channel
        ):
            before = rabbitmq._channel_pool.pool_stats()

            await rabbitmq.return_channel(durable_channel)

            assert rabbitmq._channel_pool.pool_stats() == before

        async def test_foreign_channel_doesnt_raise(self, rabbitmq, busy_pools):
            # Owned by neither pool: silently dropped rather than
            # mis-credited to whichever pool was tried first.
            await rabbitmq.return_channel(AsyncMock())

        async def test_foreign_channel_leaves_the_non_durable_pool_alone(
            self, rabbitmq, busy_pools
        ):
            before = rabbitmq._channel_pool.pool_stats()

            await rabbitmq.return_channel(AsyncMock())

            assert rabbitmq._channel_pool.pool_stats() == before

        async def test_foreign_channel_leaves_the_durable_pool_alone(
            self, rabbitmq, busy_pools
        ):
            before = rabbitmq._durable_channel_pool.pool_stats()

            await rabbitmq.return_channel(AsyncMock())

            assert rabbitmq._durable_channel_pool.pool_stats() == before


@pytest.mark.asyncio
class TestGetTemporaryChannel:
    """
    Tests for get_temporary_channel, which creates a channel directly from
    the connection, bypassing the pool. This is useful for operations that
    may leave the channel with stale cache (e.g., queue deletion).
    """

    @pytest.fixture
    def temp_mock_chan(self, mocker):
        """A separate mock channel for temporary channel tests."""
        chan = mocker.MagicMock()
        chan.is_closed = False
        chan.close = AsyncMock()
        return chan

    @pytest.fixture(autouse=True)
    def setup_connection(self, rabbitmq, mock_conn, temp_mock_chan):
        rabbitmq._connection = mock_conn
        mock_conn.is_closed = False
        mock_conn.channel = AsyncMock(return_value=temp_mock_chan)

    async def test_creates_channel_from_connection(
        self, rabbitmq, mock_conn, temp_mock_chan
    ):
        async with rabbitmq.get_temporary_channel() as channel:
            assert channel == temp_mock_chan

        mock_conn.channel.assert_called_once()

    async def test_closes_channel_after_use(self, rabbitmq, temp_mock_chan):
        temp_mock_chan.is_closed = False

        async with rabbitmq.get_temporary_channel():
            pass

        temp_mock_chan.close.assert_called_once()

    async def test_does_not_use_pool(self, rabbitmq):
        mock_pool = AsyncMock()
        rabbitmq._channel_pool = mock_pool

        async with rabbitmq.get_temporary_channel():
            pass

        mock_pool.get_channel.assert_not_called()
        mock_pool.return_channel.assert_not_called()

    async def test_does_not_use_durable_pool(self, rabbitmq):
        mock_pool = AsyncMock()
        rabbitmq._durable_channel_pool = mock_pool

        async with rabbitmq.get_temporary_channel():
            pass

        mock_pool.get_channel.assert_not_called()
        mock_pool.return_channel.assert_not_called()

    async def test_reconnects_if_connection_closed(
        self, rabbitmq, mock_conn, temp_mock_chan, mocker
    ):
        mock_conn.is_closed = True
        spy = mocker.patch.object(rabbitmq, "connect")

        async with rabbitmq.get_temporary_channel():
            pass

        spy.assert_called_once()

    async def test_reconnects_if_no_connection(
        self, rabbitmq, mock_conn, temp_mock_chan, mocker
    ):
        rabbitmq._connection = None

        # connect() will set up the connection with our mock
        async def fake_connect():
            rabbitmq._connection = mock_conn
            mock_conn.is_closed = False

        spy = mocker.patch.object(rabbitmq, "connect", side_effect=fake_connect)

        async with rabbitmq.get_temporary_channel():
            pass

        spy.assert_called_once()

    async def test_closes_channel_even_on_exception(self, rabbitmq, temp_mock_chan):
        temp_mock_chan.is_closed = False

        with pytest.raises(ValueError):
            async with rabbitmq.get_temporary_channel():
                raise ValueError("Test exception")

        temp_mock_chan.close.assert_called_once()

    async def test_closes_channel_even_when_is_closed_is_true(
        self, rabbitmq, temp_mock_chan
    ):
        # is_closed=True at finally time does not mean "no cleanup
        # needed": RobustChannel auto-reopens after a broker-side
        # close, and is_closed can flip True transiently while a new
        # underlying AMQP channel is being opened by _on_close's
        # restore() callback. Calling close() unconditionally clears
        # the restore signal and prevents the auto-reopen from
        # producing an orphan channel at the broker.
        temp_mock_chan.is_closed = True

        async with rabbitmq.get_temporary_channel():
            pass

        temp_mock_chan.close.assert_called_once()

    async def test_swallows_exceptions_from_close(self, rabbitmq, temp_mock_chan):
        # A double-close or a channel that's already gone server-side
        # may raise; the finally must not propagate that.
        temp_mock_chan.is_closed = False
        temp_mock_chan.close.side_effect = RuntimeError("already closed")

        # Should not raise.
        async with rabbitmq.get_temporary_channel():
            pass

        temp_mock_chan.close.assert_called_once()
