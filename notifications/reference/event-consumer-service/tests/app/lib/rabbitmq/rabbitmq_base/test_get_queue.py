# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from unittest.mock import AsyncMock

import aio_pika
import pytest
import pytest_asyncio
from notification_common.auth import principal_id
from notification_common.errors.errors import QueueNotFoundError

from app.lib.queue_names import redact_reconnect_token
from app.lib.rabbitmq import rabbitmq_base
from app.lib.rabbitmq.durable_queue_consumer import DurableQueueConsumer
from app.lib.rabbitmq.non_durable_queue_consumer import NonDurableQueueConsumer
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.queue_id_bounds import MAX_QUEUE_ID_LENGTH
from tests.fixtures.reconnect_token import RECONNECT_TOKEN, REFERENCE_SHAPED_TOKEN


@pytest.mark.asyncio
class TestGetQueue:
    """
    Tests for get_queue which first checks queue existence with a temporary
    channel (to avoid stale cache issues) then returns the queue from the
    pool channel.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def connect(self):
        await RabbitMQBase.connector.connect()

    @pytest.fixture
    def mock_temp_chan(self, mocker):
        """Create a mock temporary channel for existence checks."""
        temp_chan = mocker.MagicMock()
        temp_chan.declare_queue = mocker.AsyncMock()
        return temp_chan

    @pytest.fixture
    def mock_temporary_channel_context(self, mocker, mock_temp_chan):
        """Mock the get_temporary_channel context manager."""
        mock_context_manager = mocker.AsyncMock()
        mock_context_manager.__aenter__.return_value = mock_temp_chan
        mocker.patch.object(
            RabbitMQBase.connector,
            "get_temporary_channel",
            return_value=mock_context_manager,
        )
        return mock_temp_chan

    async def test_checks_queue_exists_with_temp_channel_first(
        self, mock_chan, mock_temporary_channel_context, mocker
    ):
        """
        The temp channel check prevents stale cache issues where a pool channel
        might have cached that a queue exists when it was actually deleted.
        """
        mocker.patch.object(RabbitMQBase, "_queue_name", return_value="test-name")
        await RabbitMQBase.get_queue(mock_chan, "test-queue-id")

        mock_temporary_channel_context.declare_queue.assert_called_once_with(
            "test-name",
            passive=True,
            robust=False,
        )

    async def test_gets_queue_with_pool_channel_after_temp_check(
        self, mock_chan, mock_temporary_channel_context, mocker
    ):
        mocker.patch.object(RabbitMQBase, "_queue_name", return_value="test-name")
        result = await RabbitMQBase.get_queue(mock_chan, "test-queue-id")

        mock_chan.declare_queue.assert_called_once_with(
            "test-name",
            passive=True,
            robust=False,
        )
        assert result == mock_chan.declare_queue.return_value

    async def test_looks_up_queue_name_by_id(
        self, mock_chan, mock_temporary_channel_context, mocker
    ):
        # Exactly once: the exportable spelling for the log line and the
        # not-found error is now derived from this one name by
        # `redact_queue_name`, rather than assembled by a second call to
        # the builder. A real string is returned because that name is fed
        # straight into the redaction, which reads it.
        spy = mocker.patch.object(
            RabbitMQBase, "_queue_name", return_value="event-queue:test-queue-id"
        )

        await RabbitMQBase.get_queue(mock_chan, "test-queue-id")

        spy.assert_called_once_with("test-queue-id")

    async def test_returns_queue_from_pool_channel(
        self, mock_chan, mock_temporary_channel_context
    ):
        expected = mock_chan.declare_queue.return_value
        result = await RabbitMQBase.get_queue(mock_chan, "test-queue-id")
        assert result == expected

    async def test_raises_error_if_temp_channel_check_fails(
        self, mock_chan, mock_temporary_channel_context, mocker
    ):
        """
        If the temp channel check fails on all retry attempts,
        raise QueueNotFoundError before trying the pool channel.
        """
        mocker.patch("asyncio.sleep")
        mock_temporary_channel_context.declare_queue.side_effect = (
            aio_pika.exceptions.ChannelClosed(None, None)
        )

        with pytest.raises(QueueNotFoundError):
            await RabbitMQBase.get_queue(mock_chan, "test-id")

        mock_chan.declare_queue.assert_not_called()

    async def test_retries_temp_check_on_transient_failure(
        self, mock_chan, mock_temporary_channel_context, mocker
    ):
        """
        A transient NOT_FOUND on the temp channel (e.g. RabbitMQ
        still loading durable queues from disk after a restart)
        is retried and succeeds.
        """
        mocker.patch("asyncio.sleep")
        closed = aio_pika.exceptions.ChannelClosed(None, None)
        success = mocker.MagicMock()
        mock_temporary_channel_context.declare_queue.side_effect = [
            closed,
            success,
        ]

        await RabbitMQBase.get_queue(mock_chan, "test-id")

        assert mock_temporary_channel_context.declare_queue.call_count == 2
        mock_chan.declare_queue.assert_called_once()

    async def test_temp_check_retries_expected_number_of_times(
        self, mock_chan, mock_temporary_channel_context, mocker
    ):
        """
        The temp channel check retries exactly
        _QUEUE_EXISTS_RETRIES times before giving up.
        """
        mock_sleep = mocker.patch("asyncio.sleep")
        mock_temporary_channel_context.declare_queue.side_effect = (
            aio_pika.exceptions.ChannelClosed(None, None)
        )

        with pytest.raises(QueueNotFoundError):
            await RabbitMQBase.get_queue(mock_chan, "test-id")

        retries = RabbitMQBase._QUEUE_EXISTS_RETRIES
        assert mock_temporary_channel_context.declare_queue.call_count == retries
        assert mock_sleep.call_count == retries - 1

    async def test_raises_error_if_pool_channel_get_fails(
        self, mock_chan, mock_temporary_channel_context
    ):
        """
        If the temp check passes but the pool channel get fails,
        still raise an error.
        """
        mock_chan.declare_queue.side_effect = aio_pika.exceptions.ChannelClosed(
            None, None
        )

        with pytest.raises(QueueNotFoundError):
            await RabbitMQBase.get_queue(mock_chan, "test-id")

    async def test_uses_robust_false_to_prevent_stale_restore(
        self, mock_chan, mock_temporary_channel_context, mocker
    ):
        """
        Both the temp channel and pool channel must use robust=False
        so that aio_pika's RobustChannel does not store passive queue
        references. Without this, a RabbitMQ restart causes an
        infinite reconnect loop when the stored passive declares
        fail with NOT_FOUND for non-durable queues that no longer
        exist.
        """
        mocker.patch.object(
            RabbitMQBase,
            "_queue_name",
            return_value="q",
        )
        await RabbitMQBase.get_queue(mock_chan, "id")

        temp_call = mock_temporary_channel_context.declare_queue.call_args
        pool_call = mock_chan.declare_queue.call_args

        assert temp_call.kwargs.get("robust") is False
        assert pool_call.kwargs.get("robust") is False


@pytest.mark.asyncio
class TestGetQueueRendersAReferenceShapedTokenAsAHash:
    """
    A lookup that fails must not echo the client's literal back.

    ``get_queue`` is the one path that holds a name for a queue whose
    existence is not established, and on the non-durable side the id is a
    reconnect token straight off the wire. A client presenting
    ``sha256-<12 hex>`` as its token would otherwise see that exact value in
    the not-found error and the retry log line, and so file its failed
    lookup under another stream's ``queue_ref``.

    That it is safe to render this path with ``redact_queue_name`` -- which
    decides by the name's SHAPE -- is exactly what these pin: the id it
    finds is always hashed, with no pass-through for one that already looks
    like a reference.
    """

    @pytest.fixture
    def queue_missing(self, mocker):
        """Every existence probe reports the queue gone."""
        temp_chan = mocker.MagicMock()
        temp_chan.declare_queue = mocker.AsyncMock(
            side_effect=aio_pika.exceptions.ChannelClosed(404, "NOT_FOUND")
        )
        context = mocker.AsyncMock()
        context.__aenter__.return_value = temp_chan
        mocker.patch.object(
            RabbitMQBase.connector, "get_temporary_channel", return_value=context
        )
        mocker.patch.object(rabbitmq_base.asyncio, "sleep", new_callable=AsyncMock)
        return temp_chan

    @pytest.fixture
    def failed_lookup(self, queue_missing, mock_chan, caplog):
        """Drive a failed non-durable lookup and hand back what it produced."""

        async def _run(queue_id=REFERENCE_SHAPED_TOKEN):
            with caplog.at_level(logging.DEBUG, logger=rabbitmq_base.logger.name):
                with pytest.raises(QueueNotFoundError) as raised:
                    await NonDurableQueueConsumer.get_queue(mock_chan, queue_id)
            return raised.value, caplog.records

        return _run

    async def test_the_broker_is_still_asked_for_the_verbatim_name(
        self, failed_lookup, queue_missing
    ):
        # The redaction is for the text only: the broker knows the queue by
        # the literal the client sent and by nothing else.
        await failed_lookup()

        queue_missing.declare_queue.assert_any_call(
            f"event-queue:{REFERENCE_SHAPED_TOKEN}:nd",
            passive=True,
            robust=False,
        )

    async def test_the_not_found_error_hashes_the_clients_literal(self, failed_lookup):
        # Read through `str`, which is where the log-only internal message
        # surfaces -- the same observable the ConsumerCancelledError
        # redaction tests use.
        error, _ = await failed_lookup()

        assert REFERENCE_SHAPED_TOKEN not in str(error)

    async def test_the_not_found_error_names_the_hashed_reference(self, failed_lookup):
        error, _ = await failed_lookup()
        expected = redact_reconnect_token(REFERENCE_SHAPED_TOKEN)

        assert expected in str(error)

    async def test_the_retry_log_line_is_emitted(self, failed_lookup):
        # Guards the guard below: an empty capture would make it vacuous.
        _, records = await failed_lookup()

        assert [r for r in records if "not found on attempt" in r.getMessage()] != []

    async def test_the_retry_log_line_hashes_the_clients_literal(self, failed_lookup):
        _, records = await failed_lookup()

        assert [r for r in records if REFERENCE_SHAPED_TOKEN in r.getMessage()] == []

    async def test_no_rendering_carries_an_ordinary_token(self, failed_lookup):
        error, records = await failed_lookup(RECONNECT_TOKEN)

        assert RECONNECT_TOKEN not in str(error) + "".join(
            r.getMessage() for r in records
        )

    async def test_a_durable_lookup_renders_its_id_verbatim(
        self, queue_missing, mock_chan
    ):
        # The other half of the split: a durable id authorizes nothing, and
        # an operator needs it exactly as spelled.
        with pytest.raises(QueueNotFoundError) as raised:
            await DurableQueueConsumer.get_queue(mock_chan, "my-app-queue")

        assert "event-queue:my-app-queue" in str(raised.value)


@pytest.mark.asyncio
class TestQueueName:
    """
    The broker name is derived from the queue id and nothing else.

    A broker queue name is immutable once declared, so mixing an identity
    string into it means any change to that string -- a different
    principal-id claim, an identity-provider migration, a re-created
    service account -- silently orphans every queue the client owns. These
    pin the id-only derivation from three directions: the exact shape, the
    absence of any dependence on authentication state or on which
    principal is calling, and the fact that the naming path does not
    resolve a principal at all.
    """

    async def test_returns_the_prefix_joined_to_the_queue_id(
        self, mock_queue_name, mock_queue_id
    ):
        assert await RabbitMQBase._queue_name(mock_queue_id) == mock_queue_name

    async def test_does_not_resolve_the_principal_id(self, mock_queue_id, mocker):
        """
        Naming a queue never resolves the caller's identity.

        ``principal_id`` is patched where it lives, in
        ``notification_common.auth``: ``rabbitmq_base`` no longer imports
        it, so there is no module attribute here to patch. That import
        being gone is half the contract -- token validation is now an
        explicit ``authenticate()`` step at each entry point, not a side
        effect of building a name.
        """
        resolve = mocker.patch.object(principal_id, "principal_id")

        await RabbitMQBase._queue_name(mock_queue_id)

        resolve.assert_not_called()

    @pytest.mark.parametrize("enabled", [True, False])
    async def test_is_the_same_name_whatever_the_authentication_state(
        self, mock_queue_name, mock_queue_id, authentication_enabled, enabled
    ):
        """
        Turning authentication on or off does not rename an existing queue.

        The old naming picked a literal ``authn-disabled`` principal when
        authentication was off, so flipping the setting on a running
        deployment renamed every queue and stranded its buffered messages.
        """
        authentication_enabled(enabled)

        assert await RabbitMQBase._queue_name(mock_queue_id) == mock_queue_name

    async def test_max_length_queue_id_stays_under_rabbitmq_byte_limit(self):
        """
        A maximum-length 200-char queue_id (upper bound of
        ^[A-Za-z0-9._-]{1,200}$) must yield a _queue_name whose UTF-8 byte
        length is strictly under RabbitMQ's 255-byte limit. Guards the
        SDD SR-5.2 arithmetic (11 + 1 + 200 = 212 today for a durable
        queue) against a future prefix change. The non-durable spelling,
        which adds the longer ``:nd`` suffix, is guarded alongside the rest
        of that subclass's naming in
        ``non_durable_queue_consumer/test_queue.py``.
        """
        max_queue_id = "a" * MAX_QUEUE_ID_LENGTH

        name = await RabbitMQBase._queue_name(max_queue_id)

        assert len(name.encode("utf-8")) < 255
