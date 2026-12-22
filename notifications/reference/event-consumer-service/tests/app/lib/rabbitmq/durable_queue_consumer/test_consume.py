# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from notification_common.errors.errors import (
    AuthorizationError,
    QueueNotFoundError,
    UnprocessableError,
)

from app.config import settings as _settings_module

from app.lib.permissions import permissions
from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.pool_release import releases_of
from tests.fixtures.queue_id_bounds import MALFORMED_QUEUE_IDS, MALFORMED_QUEUE_ID_IDS
from tests.app.lib.rabbitmq.durable_queue_consumer.samples import GATED_QUEUE_ID


@pytest.mark.asyncio
class TestConsumeWithAcks:

    @pytest_asyncio.fixture(autouse=True)
    async def connect_rabbitmq(self, consumer):
        await consumer.connector.connect()

    async def test_raises_error_if_not_allowed(self, consumer, mocker):
        mocker.patch.object(
            permissions,
            "raise_if_cant_consume_durable",
            side_effect=AuthorizationError("pe"),
        )

        with pytest.raises(AuthorizationError, match="pe"):
            await consumer.consume_with_acks("test-id")

    async def test_returns_generator_and_ack_tracker(
        self,
        consumer,
        mock_consume_with_acks,
        mock_channel_direct,
        mock_temp_chan,
    ):
        generator, ack_tracker = await consumer.consume_with_acks("test-id")

        assert ack_tracker is not None
        assert isinstance(ack_tracker, AckTracker)

        # Clean up the generator
        await generator.aclose()

    async def test_acquires_from_the_durable_pool(
        self,
        consumer,
        mock_consume_with_acks,
        mock_channel_direct,
        mock_temp_chan,
    ):
        DurableQueueConsumer.connector.get_channel_direct.reset_mock()
        generator, _ = await consumer.consume_with_acks("test-id")
        await generator.aclose()

        DurableQueueConsumer.connector.get_channel_direct.assert_called_once_with(
            durable_pool=True
        )

    async def test_sets_prefetch_on_channel(
        self,
        consumer,
        mock_consume_with_acks,
        mock_channel_direct,
        mock_temp_chan,
    ):
        mock_channel_direct.set_qos.reset_mock()
        generator, _ = await consumer.consume_with_acks("test-id")
        await generator.aclose()

        mock_channel_direct.set_qos.assert_called_once_with(prefetch_count=20)

    async def test_uses_configured_prefetch_count(
        self,
        consumer,
        mock_consume_with_acks,
        mock_channel_direct,
        mock_temp_chan,
        mocker,
    ):
        mocker.patch.object(
            _settings_module.settings,
            "durable_consumer_prefetch_count",
            50,
        )

        mock_channel_direct.set_qos.reset_mock()

        generator, _ = await consumer.consume_with_acks("test-id")
        await generator.aclose()

        mock_channel_direct.set_qos.assert_any_call(prefetch_count=50)

    async def test_yields_messages_with_delivery_tags(
        self,
        consumer,
        mock_consume_with_acks,
        mock_channel_direct,
        mock_temp_chan,
    ):
        generator, _ = await consumer.consume_with_acks("test-id")

        messages = []
        async for msg in generator:
            messages.append(msg)

        assert len(messages) == 3
        assert [m.delivery_tag for m in messages] == [1, 2, 3]

    async def test_returns_channel_on_cleanup(
        self,
        consumer,
        mock_consume_with_acks,
        mock_channel_direct,
        mock_temp_chan,
    ):
        generator, _ = await consumer.consume_with_acks("test-id")
        await anext(generator)
        await generator.aclose()

        return_channel = DurableQueueConsumer.connector.return_channel
        assert releases_of(return_channel, mock_channel_direct) == 1

    async def test_passes_authz_check(
        self,
        consumer,
        mock_consume_with_acks,
        mock_channel_direct,
        mock_temp_chan,
    ):
        generator, _ = await consumer.consume_with_acks("test-id")
        # Must iterate to trigger the inner generator code
        await anext(generator)
        await generator.aclose()

        mock = RabbitMQBase._consume_with_client_acks
        mock.assert_called_once()
        call_args = mock.call_args
        assert call_args[0][1] == permissions.can_consume_durable_queue_event

    async def test_releases_channel_when_set_qos_raises(
        self,
        consumer,
        mock_channel_direct,
        mock_temp_chan,
        mocker,
    ):
        # Repro: between get_channel_direct() and the consumer's own
        # try/finally, set_qos can raise (broker error, connection
        # drop). The pool checkout must be released even though the
        # consumer was never constructed.
        mocker.patch.object(
            mock_channel_direct,
            "set_qos",
            new=AsyncMock(side_effect=RuntimeError("qos boom")),
        )

        with pytest.raises(RuntimeError, match="qos boom"):
            await consumer.consume_with_acks("test-id")

        return_channel = DurableQueueConsumer.connector.return_channel
        assert releases_of(return_channel, mock_channel_direct) == 1

    async def test_releases_channel_when_get_queue_raises(
        self,
        consumer,
        mock_channel_direct,
        mock_temp_chan,
        mocker,
    ):
        # Same gap, exercised on the get_queue step (which itself can
        # raise QueueNotFoundError on a passive declare).
        mocker.patch.object(
            RabbitMQBase,
            "get_queue",
            side_effect=RuntimeError("queue boom"),
        )

        with pytest.raises(RuntimeError, match="queue boom"):
            await consumer.consume_with_acks("test-id")

        return_channel = DurableQueueConsumer.connector.return_channel
        assert releases_of(return_channel, mock_channel_direct) == 1

    async def test_releases_channel_on_cancellation_in_setup(
        self,
        consumer,
        mock_channel_direct,
        mock_temp_chan,
        mocker,
    ):
        # CancelledError variant: a gRPC stream cancelled mid-setup
        # must still release the pool checkout. CancelledError is
        # BaseException (since 3.8), not Exception, so a bare
        # `except Exception:` would not catch it.
        mocker.patch.object(
            RabbitMQBase,
            "get_queue",
            side_effect=asyncio.CancelledError(),
        )

        with pytest.raises(asyncio.CancelledError):
            await consumer.consume_with_acks("test-id")

        return_channel = DurableQueueConsumer.connector.return_channel
        assert releases_of(return_channel, mock_channel_direct) == 1


@pytest.mark.asyncio
class TestConsume:
    """The server-delayed-ack durable consume path (DurableQueueConsumer.consume)."""

    @pytest_asyncio.fixture(autouse=True)
    async def connect_rabbitmq(self, consumer):
        await consumer.connector.connect()

    async def test_raises_error_if_not_allowed(self, consumer, mocker):
        mocker.patch.object(
            permissions,
            "raise_if_cant_consume_durable",
            side_effect=AuthorizationError("pe"),
        )

        with pytest.raises(AuthorizationError, match="pe"):
            async for _ in consumer.consume("test-id"):
                pass

    async def test_acquires_from_the_durable_pool(
        self, consumer, mock_consume_delayed, mock_channel_direct, mock_temp_chan
    ):
        DurableQueueConsumer.connector.get_channel_direct.reset_mock()

        async for _ in consumer.consume("test-id"):
            break

        DurableQueueConsumer.connector.get_channel_direct.assert_called_once_with(
            durable_pool=True
        )

    async def test_sets_configured_prefetch_on_channel(
        self,
        consumer,
        mock_consume_delayed,
        mock_channel_direct,
        mock_temp_chan,
        mocker,
    ):
        mocker.patch.object(
            _settings_module.settings, "durable_consumer_prefetch_count", 7
        )
        mock_channel_direct.set_qos.reset_mock()

        async for _ in consumer.consume("test-id"):
            break

        mock_channel_direct.set_qos.assert_any_call(prefetch_count=7)

    async def test_yields_messages(
        self, consumer, mock_consume_delayed, mock_channel_direct, mock_temp_chan
    ):
        messages = [msg async for msg in consumer.consume("test-id")]

        assert len(messages) == 3
        assert all(m.message == {"a": "b"} for m in messages)

    async def test_passes_durable_authz_check(
        self, consumer, mock_consume_delayed, mock_channel_direct, mock_temp_chan
    ):
        async for _ in consumer.consume("test-id"):
            break

        mock = RabbitMQBase._consume_with_delayed_acks
        mock.assert_called_once()
        assert mock.call_args[0][1] == permissions.can_consume_durable_queue_event

    async def test_returns_channel_on_cleanup(
        self, consumer, mock_consume_delayed, mock_channel_direct, mock_temp_chan
    ):
        # Drain fully so the outer generator's finally (consumer.aclose())
        # runs, which triggers the inner generator's cleanup callback.
        async for _ in consumer.consume("test-id"):
            pass

        return_channel = DurableQueueConsumer.connector.return_channel
        assert releases_of(return_channel, mock_channel_direct) == 1

    async def test_releases_channel_when_set_qos_raises(
        self, consumer, mock_channel_direct, mock_temp_chan, mocker
    ):
        # set_qos can raise between checkout and the consumer's own
        # try/finally; the pool checkout must still be released.
        mocker.patch.object(
            mock_channel_direct,
            "set_qos",
            new=AsyncMock(side_effect=RuntimeError("qos boom")),
        )

        with pytest.raises(RuntimeError, match="qos boom"):
            async for _ in consumer.consume("test-id"):
                pass

        return_channel = DurableQueueConsumer.connector.return_channel
        assert releases_of(return_channel, mock_channel_direct) == 1

    async def test_releases_channel_when_get_queue_raises(
        self, consumer, mock_channel_direct, mock_temp_chan, mocker
    ):
        mocker.patch.object(
            RabbitMQBase, "get_queue", side_effect=RuntimeError("queue boom")
        )

        with pytest.raises(RuntimeError, match="queue boom"):
            async for _ in consumer.consume("test-id"):
                pass

        return_channel = DurableQueueConsumer.connector.return_channel
        assert releases_of(return_channel, mock_channel_direct) == 1

    async def test_releases_channel_on_cancellation_in_setup(
        self, consumer, mock_channel_direct, mock_temp_chan, mocker
    ):
        # CancelledError is BaseException, not Exception; the bare
        # `except BaseException` guard must still release the checkout.
        mocker.patch.object(
            RabbitMQBase, "get_queue", side_effect=asyncio.CancelledError()
        )

        with pytest.raises(asyncio.CancelledError):
            async for _ in consumer.consume("test-id"):
                pass

        return_channel = DurableQueueConsumer.connector.return_channel
        assert releases_of(return_channel, mock_channel_direct) == 1


@pytest.mark.asyncio
class TestAuthorizeConsume:
    """
    The REST durable stream's pre-flight: validate, then the consume gate,
    then the existence check, all before the stream opens.
    """

    @pytest.fixture
    def lookup(self, mocker, mock_queue):
        return mocker.patch.object(
            DurableQueueConsumer, "get_queue", return_value=mock_queue
        )

    @pytest.fixture
    def consume_gate(self, mocker):
        return mocker.patch.object(permissions, "raise_if_cant_consume_durable")

    @pytest.fixture
    def refusing_consume_gate(self, consume_gate):
        consume_gate.side_effect = AuthorizationError("refused")
        return consume_gate

    async def test_gates_the_named_queue(
        self, consumer, mock_channel_context, lookup, consume_gate
    ):
        await consumer.authorize_consume(GATED_QUEUE_ID)

        consume_gate.assert_called_once_with(GATED_QUEUE_ID)

    async def test_looks_the_queue_up_on_a_durable_pool_channel(
        self, consumer, mock_channel_context, lookup, consume_gate
    ):
        await consumer.authorize_consume(GATED_QUEUE_ID)

        DurableQueueConsumer.connector.get_channel.assert_called_once_with(
            durable_pool=True
        )

    async def test_looks_up_the_named_queue(
        self, consumer, mock_channel_context, mock_chan, lookup, consume_gate
    ):
        await consumer.authorize_consume(GATED_QUEUE_ID)

        lookup.assert_called_once_with(mock_chan, GATED_QUEUE_ID)

    async def test_permitted_caller_naming_a_missing_queue_gets_not_found(
        self, consumer, mock_channel_context, lookup, consume_gate
    ):
        lookup.side_effect = QueueNotFoundError(GATED_QUEUE_ID)

        with pytest.raises(QueueNotFoundError):
            await consumer.authorize_consume(GATED_QUEUE_ID)

    @pytest.mark.parametrize("queue_exists", [True, False], ids=["exists", "missing"])
    async def test_refused_caller_gets_authorization_error(
        self,
        consumer,
        mock_channel_context,
        lookup,
        refusing_consume_gate,
        queue_exists,
    ):
        # The same answer whether or not the queue exists.
        if not queue_exists:
            lookup.side_effect = QueueNotFoundError(GATED_QUEUE_ID)

        with pytest.raises(AuthorizationError, match="refused"):
            await consumer.authorize_consume(GATED_QUEUE_ID)

    async def test_refused_caller_takes_no_channel(
        self, consumer, mock_channel_context, lookup, refusing_consume_gate
    ):
        with pytest.raises(AuthorizationError):
            await consumer.authorize_consume(GATED_QUEUE_ID)

        DurableQueueConsumer.connector.get_channel.assert_not_called()

    async def test_refused_caller_never_looks_the_queue_up(
        self, consumer, mock_channel_context, lookup, refusing_consume_gate
    ):
        with pytest.raises(AuthorizationError):
            await consumer.authorize_consume(GATED_QUEUE_ID)

        lookup.assert_not_called()

    @pytest.mark.parametrize(
        "invalid_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    async def test_malformed_id_is_refused_before_the_gate(
        self, consumer, mock_channel_context, lookup, consume_gate, invalid_id
    ):
        with pytest.raises(UnprocessableError):
            await consumer.authorize_consume(invalid_id)

        consume_gate.assert_not_called()
