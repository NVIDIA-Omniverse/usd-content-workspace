# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
from unittest.mock import MagicMock, AsyncMock

import aio_pika
import pytest
import pytest_asyncio

from app.lib.queue_names import redact_queue_name
from app.lib.rabbitmq import rabbitmq_base
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from app.lib.rabbitmq.consumer_start import DeliveryBuffer
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.consumer_liveness import LIVENESS_QUEUE_NAME
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT, record_text
from tests.fixtures.reconnect_token import NON_DURABLE_QUEUE_NAME, RECONNECT_TOKEN


@pytest.mark.asyncio
class TestCancelQueueConsumer:
    async def test_calls_cancel_with_tag(self, mock_queue: aio_pika.abc.AbstractQueue):
        # noinspection PyTypeChecker
        mocked_cancel: AsyncMock = mock_queue.cancel

        await RabbitMQBase._cancel_queue_consumer("tag", mock_queue)
        mocked_cancel.assert_called_once_with("tag")

    @pytest_asyncio.fixture
    async def cancel_failure_record(self, mock_queue, caplog):
        """Cancel against a queue whose cancel raises; the one ERROR record."""
        # noinspection PyTypeChecker
        mocked_cancel: AsyncMock = mock_queue.cancel
        mocked_cancel.side_effect = Exception(SENTINEL_EXCEPTION_TEXT)

        # Must not raise even though the cancel failed.
        await RabbitMQBase._cancel_queue_consumer("tag", mock_queue)

        (record,) = [
            r
            for r in caplog.records
            if r.getMessage().startswith("Failed to cancel consumer")
        ]
        return record

    async def test_logs_the_cancel_failure_naming_the_queue(
        self, mock_queue, cancel_failure_record
    ):
        assert cancel_failure_record.getMessage() == (
            f"Failed to cancel consumer on queue '{mock_queue.name}'"
        )

    async def test_logs_the_cancel_failure_at_error(self, cancel_failure_record):
        assert cancel_failure_record.levelno == logging.ERROR

    async def test_the_cancel_failure_log_keeps_the_frames(self, cancel_failure_record):
        assert "in _cancel_queue_consumer" in cancel_failure_record.exc_text

    async def test_the_cancel_failure_log_holds_no_exception_text(
        self, cancel_failure_record
    ):
        assert SENTINEL_EXCEPTION_TEXT not in record_text(cancel_failure_record)


@pytest.mark.asyncio
class TestCancelQueueConsumerRedactsANonDurableName:
    """
    Both lines this helper writes name the queue, and it runs on every
    non-durable stream's teardown.

    A non-durable broker name embeds the stream's reconnect token, so the
    success line -- emitted on the ordinary path, once per stream -- and
    the failure line are each a per-stream opportunity to write that token
    into the logs. The durable spelling is left verbatim
    elsewhere because an operator needs it to find the queue in the broker;
    here there is nothing an operator can do with the real name that the
    reference does not also let them do.
    """

    @pytest.fixture
    def non_durable_queue(self, mock_queue):
        mock_queue.name = NON_DURABLE_QUEUE_NAME
        return mock_queue

    @pytest.fixture
    def cancel_records(self, caplog, non_durable_queue):
        async def _run(failing=False):
            if failing:
                non_durable_queue.cancel.side_effect = Exception("Cancel failed")

            with caplog.at_level(logging.DEBUG, logger=rabbitmq_base.logger.name):
                await RabbitMQBase._cancel_queue_consumer("tag", non_durable_queue)
            return caplog.records

        return _run

    async def test_the_success_line_is_emitted(self, cancel_records):
        # Guards the guards below: an empty capture would make them vacuous.
        assert await cancel_records() != []

    async def test_the_success_line_does_not_carry_the_token(self, cancel_records):
        records = await cancel_records()

        assert not any(RECONNECT_TOKEN in r.getMessage() for r in records)

    async def test_the_success_line_names_the_redacted_name(self, cancel_records):
        records = await cancel_records()
        expected = redact_queue_name(NON_DURABLE_QUEUE_NAME)

        assert any(expected in r.getMessage() for r in records)

    async def test_the_failure_line_does_not_carry_the_token(self, cancel_records):
        records = await cancel_records(failing=True)

        assert not any(RECONNECT_TOKEN in r.getMessage() for r in records)

    async def test_the_failure_line_names_the_redacted_name(self, cancel_records):
        records = await cancel_records(failing=True)
        expected = redact_queue_name(NON_DURABLE_QUEUE_NAME)

        assert any(expected in r.getMessage() for r in records)

    async def test_the_broker_is_still_asked_to_cancel_the_real_consumer(
        self, cancel_records, non_durable_queue
    ):
        # The redaction is for the text only: the cancel itself is
        # untouched.
        await cancel_records()

        non_durable_queue.cancel.assert_awaited_once_with("tag")


@pytest.mark.asyncio
class TestNackPrefetchedMessages:
    async def test_nacks_all_messages_in_queue(self):
        """Test that all messages in the queue are nacked."""
        messages_queue = DeliveryBuffer()

        # Create mock messages
        mock_messages = []
        for i in range(3):
            mock_msg = MagicMock()
            mock_msg.nack = AsyncMock()
            mock_messages.append(mock_msg)
            await messages_queue.put(mock_msg)

        # Call the method
        await RabbitMQBase._nack_prefetched_messages(messages_queue)

        # Verify all messages were nacked with requeue=True
        for mock_msg in mock_messages:
            mock_msg.nack.assert_called_once_with(requeue=True)

        # Queue should be empty
        assert messages_queue.empty()

    async def test_nacks_with_requeue_true(self):
        """Test that messages are always nacked with requeue=True."""
        messages_queue = DeliveryBuffer()

        # Create a mock message
        mock_msg = MagicMock()
        mock_msg.nack = AsyncMock()
        await messages_queue.put(mock_msg)

        # Call the method
        await RabbitMQBase._nack_prefetched_messages(messages_queue)

        # Verify message was nacked with requeue=True
        mock_msg.nack.assert_called_once_with(requeue=True)

    async def test_handles_empty_queue(self):
        """Test that an empty queue doesn't cause issues."""
        messages_queue = DeliveryBuffer()

        # Should not raise any exceptions
        await RabbitMQBase._nack_prefetched_messages(messages_queue)

        # The queue should still be empty
        assert messages_queue.empty()

    async def test_continues_on_nack_failure(self, mocker):
        """Test that if one message nack fails, others are still processed."""
        messages_queue = DeliveryBuffer()

        # Create mock messages, with the second one failing
        mock_msg1 = MagicMock()
        mock_msg1.nack = AsyncMock()
        await messages_queue.put(mock_msg1)

        mock_msg2 = MagicMock()
        mock_msg2.nack = AsyncMock(side_effect=Exception("Nack failed"))
        await messages_queue.put(mock_msg2)

        mock_msg3 = MagicMock()
        mock_msg3.nack = AsyncMock()
        await messages_queue.put(mock_msg3)

        # Should not raise exception even if one nack fails
        await RabbitMQBase._nack_prefetched_messages(messages_queue)

        # Verify all messages were attempted to be nacked
        mock_msg1.nack.assert_called_once_with(requeue=True)
        mock_msg2.nack.assert_called_once_with(requeue=True)
        mock_msg3.nack.assert_called_once_with(requeue=True)

        # Queue should be empty
        assert messages_queue.empty()

    @pytest_asyncio.fixture
    async def nack_failure_records(self, caplog):
        """
        The module's records when nacking the one prefetched message raises an
        exception whose text is a sentinel.
        """
        messages_queue = DeliveryBuffer()
        failing = MagicMock()
        failing.nack = AsyncMock(side_effect=Exception(SENTINEL_EXCEPTION_TEXT))
        await messages_queue.put(failing)

        await RabbitMQBase._nack_prefetched_messages(messages_queue)

        return [r for r in caplog.records if r.name == rabbitmq_base.logger.name]

    async def test_logs_a_nack_failure_once_at_error(self, nack_failure_records):
        assert [(r.levelno, r.getMessage()) for r in nack_failure_records] == [
            (logging.ERROR, "Failed to nack prefetched message")
        ]

    async def test_the_nack_failure_log_holds_no_exception_text(
        self, nack_failure_records
    ):
        (record,) = nack_failure_records

        assert SENTINEL_EXCEPTION_TEXT not in record_text(record)

    async def test_seals_the_buffer(self):
        messages_queue = DeliveryBuffer()

        await RabbitMQBase._nack_prefetched_messages(messages_queue)

        assert messages_queue.sealed

    async def test_seals_the_buffer_before_it_nacks(self):
        # Sealed first, so a delivery that reaches the callback while the
        # drain runs is nacked by the callback rather than left behind.
        messages_queue = DeliveryBuffer()
        sealed_at_nack = []
        message = MagicMock()
        message.nack = AsyncMock(
            side_effect=lambda **_kwargs: sealed_at_nack.append(messages_queue.sealed)
        )
        await messages_queue.put(message)

        await RabbitMQBase._nack_prefetched_messages(messages_queue)

        assert sealed_at_nack == [True]


@pytest.mark.asyncio
class TestNackPrefetchedQueueEmptyRace:
    """The defensive QueueEmpty break in _nack_prefetched_messages (line 521)."""

    async def test_breaks_on_queue_empty_race(self, mocker):
        # empty() reports non-empty but get_nowait() raises QueueEmpty (a
        # concurrent drain). The loop must break, not spin or raise.
        fake_queue = mocker.MagicMock()
        fake_queue.empty.return_value = False
        fake_queue.get_nowait.side_effect = asyncio.QueueEmpty()

        await RabbitMQBase._nack_prefetched_messages(fake_queue)

        fake_queue.get_nowait.assert_called_once()


class TestCleanupPredicatesWithADeadChannelVerdict:
    """
    The settle side's verdict is a second, independent witness of channel
    death, and either witness alone is conclusive.

    ``consumer_lost_exc`` is the event side's: the idle liveness poll
    noticed the incarnation was gone, or one of the loop's own broker
    operations failed on the dead channel. ``channel_dead`` is the settle
    side's: a client ack/nack went to the broker and came back with a
    dead-channel error. The settle side wins the race whenever the client
    is settling at the moment of the kill -- and because that discovery is
    made on the settle side of the servicer's merge, which tears the
    generator down by cancelling its pending read, ``consumer_lost_exc``
    stays None on precisely the path where the channel is most certainly
    dead.
    """

    def test_cancel_is_skipped_on_the_settle_side_verdict_alone(self):
        # The shape that matters: no event-side witness at all, because the
        # generator was only ever cancelled out of its wait. Cancelling a
        # consumer the broker already dropped is a futile round trip.
        assert RabbitMQBase._should_cancel_consumer(None, True) is False

    def test_nacks_are_skipped_on_the_settle_side_verdict_alone(self):
        # Without this the cleanup would nack delivery tags the broker
        # requeued when it closed the channel: one logged failure per
        # outstanding delivery, on exactly the incident path.
        assert RabbitMQBase._should_nack_outstanding(None, True) is False

    def test_the_verdict_overrides_a_live_channel_consumer_loss(self):
        # A ConsumerCancelledError carrying channel_closed=False is the one
        # consumer-loss shape that normally KEEPS the nacks (a per-consumer
        # cancel on a live channel requeues nothing). The settle side's
        # verdict is checked first and still suppresses them, because the
        # settle actually reached the broker and was refused.
        consumer_lost = ConsumerCancelledError(LIVENESS_QUEUE_NAME, False)

        assert RabbitMQBase._should_nack_outstanding(consumer_lost, True) is False

    def test_the_verdict_overrides_a_live_channel_cancel_for_the_consumer(self):
        consumer_lost = ConsumerCancelledError(LIVENESS_QUEUE_NAME, False)

        assert RabbitMQBase._should_cancel_consumer(consumer_lost, True) is False

    def test_a_live_channel_verdict_leaves_the_cancel_decision_alone(self):
        # The control: with no settle-side verdict, both predicates answer
        # exactly as they did before the parameter existed.
        assert RabbitMQBase._should_cancel_consumer(None, False) is True

    def test_a_live_channel_verdict_leaves_the_nack_decision_alone(self):
        assert RabbitMQBase._should_nack_outstanding(None, False) is True

    def test_the_verdict_defaults_to_a_live_channel_for_the_cancel(self):
        # The default matters on its own: the consume paths with no
        # client-settle surface (the delayed-ack loop) call these with one
        # argument and must keep the event-side-only behaviour.
        assert RabbitMQBase._should_cancel_consumer(None) is True

    def test_the_verdict_defaults_to_a_live_channel_for_the_nacks(self):
        assert RabbitMQBase._should_nack_outstanding(None) is True
