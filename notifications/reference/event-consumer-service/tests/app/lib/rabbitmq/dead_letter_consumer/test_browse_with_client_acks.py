# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the dead-letter consume logic: the real browse loop driven
against a hand-faked message pump. No gRPC server is spun up (that is the
integration Subtask).
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.lib.rabbitmq import dead_letter_consumer
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.dead_letter_consumer.samples import undecodable_dead_letter
from tests.fixtures.consumer_liveness import PUMP_CONSUMER_TAG, expect_cleanup
from tests.fixtures.gated_consume import (
    FIRST_READ_CANCELS,
    GatedPumpedQueue,
    a_delivery,
    close_a_loop_holding_its_consumer,
    late_delivery_witness,
    settle_reclaims,
    within_deadline,
)


@pytest.mark.asyncio
class TestBrowseWithClientAcks:
    """The real DLQ browse generator decodes, tracks, and yields records."""

    @pytest_asyncio.fixture(autouse=True)
    async def not_closing(self):
        RabbitMQBase.connector.closing = False

    async def test_yields_decoded_dead_letter_record(
        self, mock_consume_boundary, dlq_queue, dead_lettered_message
    ):
        mock_consume_boundary.put_nowait(dead_lettered_message)
        tracker = AckTracker()
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, tracker)

        record = await anext(gen)
        await gen.aclose()

        assert record.origin_queue == "origin-queue"
        assert record.reason == "REASON_DELIVERY_LIMIT"

    async def test_assigns_delivery_tag_from_tracker(
        self, mock_consume_boundary, dlq_queue, make_dead_lettered_message
    ):
        message = make_dead_lettered_message(delivery_tag=42)
        mock_consume_boundary.put_nowait(message)
        tracker = AckTracker()
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, tracker)

        record = await anext(gen)
        await gen.aclose()

        assert record.delivery_tag == 42

    async def test_tracks_the_message_in_flight(
        self, mock_consume_boundary, dlq_queue, dead_lettered_message
    ):
        mock_consume_boundary.put_nowait(dead_lettered_message)
        tracker = AckTracker()
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, tracker)

        await anext(gen)
        await gen.aclose()

        # The raw message is held so the servicer can later action it.
        assert tracker.in_flight_count == 1

    async def test_returns_immediately_when_connector_closing(
        self, mock_consume_boundary, dlq_queue, mocker
    ):
        mocker.patch.object(DeadLetterConsumer.connector, "closing", True)
        tracker = AckTracker()
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, tracker)

        records = [record async for record in gen]

        assert records == []

    async def test_nacks_in_flight_message_on_cleanup(
        self, mock_consume_boundary, dlq_queue, dead_lettered_message
    ):
        mock_consume_boundary.put_nowait(dead_lettered_message)
        tracker = AckTracker()
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, tracker)

        await anext(gen)
        await gen.aclose()
        # The cleanup runs in a background task; let it complete.
        await asyncio.sleep(0)

        dead_lettered_message.nack.assert_awaited_once_with(requeue=True)

    async def test_runs_cleanup_callback_on_exit(
        self, mock_consume_boundary, dlq_queue, dead_lettered_message
    ):
        mock_consume_boundary.put_nowait(dead_lettered_message)
        tracker = AckTracker()
        cleanup = AsyncMock()
        gen = DeadLetterConsumer._browse_with_client_acks(
            dlq_queue, tracker, on_cleanup_complete=cleanup
        )

        await anext(gen)
        await gen.aclose()
        await asyncio.sleep(0)

        cleanup.assert_awaited_once()

    async def test_nacks_message_when_closing_after_dequeue(
        self, mock_consume_boundary, dlq_queue, dead_lettered_message, mocker
    ):
        # The connector starts open so the top-of-loop check passes, then flips
        # to closing as soon as the message is dequeued: the dequeued message
        # must be nacked back to the DLQ rather than yielded. The seam is
        # ``get_nowait`` because a queue with a buffered delivery takes
        # ``_next_message``'s fast path and never reaches ``get``.
        original_get_nowait = mock_consume_boundary.get_nowait

        def get_nowait_then_close():
            message = original_get_nowait()
            DeadLetterConsumer.connector.closing = True
            return message

        mocker.patch.object(
            mock_consume_boundary, "get_nowait", side_effect=get_nowait_then_close
        )
        mock_consume_boundary.put_nowait(dead_lettered_message)
        tracker = AckTracker()
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, tracker)

        records = [record async for record in gen]

        assert records == []
        dead_lettered_message.nack.assert_awaited_once_with(requeue=True)

    async def test_returns_at_bottom_of_loop_when_closing_after_yield(
        self, mock_consume_boundary, dlq_queue, make_dead_lettered_message
    ):
        # After a record is successfully yielded, the bottom-of-loop re-check
        # must observe the connector closing and stop the browse generator
        # without dequeuing the next message. Enqueue two messages but flip
        # closing right after consuming the first record: only one is yielded.
        first = make_dead_lettered_message(delivery_tag=1)
        second = make_dead_lettered_message(delivery_tag=2)
        mock_consume_boundary.put_nowait(first)
        mock_consume_boundary.put_nowait(second)
        tracker = AckTracker()
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, tracker)

        records = []
        record = await anext(gen)
        records.append(record)
        # Flip closing so the bottom-of-loop check returns instead of
        # dequeuing the second message.
        DeadLetterConsumer.connector.closing = True
        with pytest.raises(StopAsyncIteration):
            await anext(gen)

        assert [r.delivery_tag for r in records] == [1]

    async def test_reraises_an_unexpected_error_when_not_closing(
        self, mock_consume_boundary, dlq_queue, dead_lettered_message, mocker
    ):
        # The decode does not raise for a body it cannot decode; it returns a
        # placeholder instead. This pins the loop's generic exception path:
        # any other failure in the decode step while the stream is live must
        # propagate so the servicer surfaces it (no silent swallow).
        mocker.patch.object(
            dead_letter_consumer,
            "decode_dead_lettered_message",
            side_effect=ValueError("an internal bug"),
        )
        mock_consume_boundary.put_nowait(dead_lettered_message)
        tracker = AckTracker()
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, tracker)

        with pytest.raises(ValueError, match="an internal bug"):
            await anext(gen)

    async def test_an_unexpected_error_still_nacks_the_dequeued_dead_letter(
        self,
        mock_consume_boundary,
        dlq_queue,
        dead_lettered_message,
        mocker,
        background_tasks,
    ):
        # The delivery is tracked before the decode, so a decode that raises
        # ends the browse without stranding it: the cleanup hands it back.
        mocker.patch.object(
            dead_letter_consumer,
            "decode_dead_lettered_message",
            side_effect=LookupError("an internal bug"),
        )
        mock_consume_boundary.put_nowait(dead_lettered_message)
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, AckTracker())

        with pytest.raises(LookupError):
            await anext(gen)
        await gen.aclose()
        await expect_cleanup(background_tasks)

        dead_lettered_message.nack.assert_awaited_once_with(requeue=True)

    @pytest.fixture
    def decode_fails_as_shutdown_begins(self, mocker):
        """The decode step raises just as the connector starts closing."""

        def raise_after_closing(_message):
            DeadLetterConsumer.connector.closing = True
            raise ValueError("an internal bug during shutdown")

        mocker.patch.object(
            dead_letter_consumer,
            "decode_dead_lettered_message",
            side_effect=raise_after_closing,
        )

    async def test_swallows_an_unexpected_error_when_closing(
        self,
        mock_consume_boundary,
        dlq_queue,
        dead_lettered_message,
        decode_fails_as_shutdown_begins,
    ):
        # The generic exception path's other arm: if the stream is being torn
        # down, a failure in the decode step during shutdown is swallowed and
        # the generator exits cleanly instead of raising.
        mock_consume_boundary.put_nowait(dead_lettered_message)
        tracker = AckTracker()
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, tracker)

        records = [record async for record in gen]

        assert records == []

    async def test_an_unexpected_error_when_closing_still_nacks_the_dead_letter(
        self,
        mock_consume_boundary,
        dlq_queue,
        dead_lettered_message,
        decode_fails_as_shutdown_begins,
        background_tasks,
    ):
        # Tracked before the decode, so the swallowed failure does not strand
        # the delivery: the shutdown cleanup still hands it back to the DLQ.
        mock_consume_boundary.put_nowait(dead_lettered_message)
        gen = DeadLetterConsumer._browse_with_client_acks(dlq_queue, AckTracker())

        [record async for record in gen]
        await expect_cleanup(background_tasks)

        dead_lettered_message.nack.assert_awaited_once_with(requeue=True)


@pytest.mark.asyncio
@FIRST_READ_CANCELS
class TestBrowseWithClientAcksCancelledAsItsConsumerStarts:
    """
    A browse cancelled around its consumer's ConsumeOk, before the loop holds
    the tag, ends with its consumer cancelled exactly once (issue b.sb5).

    The browse never holds the tag, so its own cleanup cancels nothing; the
    reclaim its start hands the consumer to does. Without that, the DLQ would
    keep a consumer holding up to a prefetch of dead letters until its
    channel closed.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def not_closing(self):
        RabbitMQBase.connector.closing = False

    @pytest_asyncio.fixture
    async def cancelled_browse(self, cancel_the_first_read, mocker):
        queue = GatedPumpedQueue("events.dlq")
        incarnation = mocker.spy(RabbitMQBase, "_channel_incarnation")
        cleaned_up = asyncio.Event()
        on_cleanup_complete = AsyncMock(side_effect=lambda: cleaned_up.set())
        gen = DeadLetterConsumer._browse_with_client_acks(
            queue, AckTracker(), on_cleanup_complete=on_cleanup_complete
        )

        read = await cancel_the_first_read(gen, queue)
        await within_deadline(cleaned_up.wait(), "the browse cleanup did not finish")
        await settle_reclaims()

        return SimpleNamespace(
            read=read,
            queue=queue,
            incarnation=incarnation,
            on_cleanup_complete=on_cleanup_complete,
        )

    async def test_the_browse_never_resumed_with_the_tag(self, cancelled_browse):
        # Guards the tests below: a browse that resumed would hold the tag
        # and cancel the consumer itself, which is the ordinary case.
        cancelled_browse.incarnation.assert_not_called()

    async def test_the_read_ends_cancelled(self, cancelled_browse):
        assert cancelled_browse.read.cancelled()

    async def test_the_consumer_is_cancelled_exactly_once(self, cancelled_browse):
        cancelled_browse.queue.cancel.assert_awaited_once_with(PUMP_CONSUMER_TAG)

    async def test_the_browse_still_completes_its_cleanup_once(self, cancelled_browse):
        # on_cleanup_complete is what returns the browse's pool channel.
        cancelled_browse.on_cleanup_complete.assert_awaited_once()


@pytest.mark.asyncio
class TestBrowseWithClientAcksCleanupMeetingALateDelivery:
    """
    A dead letter that reaches the callback after the browse's own cleanup
    drained the buffer is still settled, exactly once, with a requeue back to
    the DLQ (issue b.sb5).

    aiormq hands each delivery over through two scheduled tasks, so one the
    broker sent just ahead of its CancelOk arrives a few loop turns after the
    cleanup's ``basic.cancel`` returned. Buffered then, it would stay
    unacknowledged until the channel closed.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def not_closing(self):
        RabbitMQBase.connector.closing = False

    @pytest_asyncio.fixture
    async def cleaned_up_browse(self, dead_lettered_message, mocker):
        queue = GatedPumpedQueue("events.dlq")
        drains_at_arrival = late_delivery_witness(queue, mocker)
        buffered = a_delivery(delivery_tag=2)
        late = a_delivery(delivery_tag=3)
        queue.deliver_during_cancel(buffered)
        queue.deliver_late_during_cancel(late)
        cleaned_up = asyncio.Event()
        on_cleanup_complete = AsyncMock(side_effect=lambda: cleaned_up.set())
        gen = DeadLetterConsumer._browse_with_client_acks(
            queue, AckTracker(), on_cleanup_complete=on_cleanup_complete
        )

        await close_a_loop_holding_its_consumer(gen, queue, dead_lettered_message)
        await within_deadline(cleaned_up.wait(), "the browse cleanup did not finish")
        await queue.settle_late_deliveries()

        return SimpleNamespace(
            drains_at_arrival=drains_at_arrival,
            yielded=dead_lettered_message,
            buffered=buffered,
            late=late,
        )

    async def test_the_late_delivery_arrives_after_the_drain(self, cleaned_up_browse):
        # Guards the tests below: an arrival before the drain is settled by
        # the drain itself, which is not the case under test.
        assert cleaned_up_browse.drains_at_arrival == [1]

    async def test_the_late_delivery_is_nacked_with_requeue_once(
        self, cleaned_up_browse
    ):
        cleaned_up_browse.late.nack.assert_awaited_once_with(requeue=True)

    async def test_the_late_delivery_is_never_acked(self, cleaned_up_browse):
        cleaned_up_browse.late.ack.assert_not_awaited()

    async def test_the_buffered_delivery_is_nacked_only_once(self, cleaned_up_browse):
        cleaned_up_browse.buffered.nack.assert_awaited_once_with(requeue=True)

    async def test_the_yielded_dead_letter_is_nacked_only_once(self, cleaned_up_browse):
        cleaned_up_browse.yielded.nack.assert_awaited_once_with(requeue=True)


@pytest.mark.asyncio
class TestBrowseWithClientAcksPastAnUndecodableBody:
    """
    A dead letter whose body could not be decoded neither ends the browse nor
    is stranded: the real decode turns it into a placeholder, which is
    yielded, tracked, and handed back to the DLQ when the browse closes.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def not_closing(self):
        RabbitMQBase.connector.closing = False

    @pytest_asyncio.fixture
    async def browsing(
        self, mock_consume_boundary, dlq_queue, make_dead_lettered_message
    ):
        """
        A browse that has read an undecodable dead letter and then a
        decodable one behind it.
        """
        undecodable = undecodable_dead_letter(
            make_dead_lettered_message, delivery_tag=1
        )
        decodable = make_dead_lettered_message(delivery_tag=2)
        mock_consume_boundary.put_nowait(undecodable)
        mock_consume_boundary.put_nowait(decodable)
        tracker = AckTracker()
        generator = DeadLetterConsumer._browse_with_client_acks(dlq_queue, tracker)

        records = [await anext(generator), await anext(generator)]

        yield SimpleNamespace(
            generator=generator,
            tracker=tracker,
            records=records,
            undecodable=undecodable,
            decodable=decodable,
        )
        await generator.aclose()

    async def test_both_dead_letters_are_yielded_in_order(self, browsing):
        # The undecodable one is a placeholder, and the browse goes on past it.
        problems = [record.undecodable_problem for record in browsing.records]

        assert problems == ["PROBLEM_NOT_JSON", None]

    async def test_the_placeholder_carries_its_session_delivery_tag(self, browsing):
        assert browsing.records[0].delivery_tag == 1

    async def test_the_undecodable_dead_letter_is_tracked(self, browsing):
        assert browsing.tracker.get(1) is browsing.undecodable

    async def test_the_undecodable_dead_letter_cannot_be_replayed(self, browsing):
        assert browsing.tracker.is_replayable(1) is False

    async def test_the_decodable_dead_letter_behind_it_can_be_replayed(self, browsing):
        assert browsing.tracker.is_replayable(2) is True

    async def test_the_undecodable_origin_queue_is_cached(self, browsing):
        assert browsing.tracker.origin_queue(1) == "origin-queue"

    async def test_closing_the_browse_nacks_the_undecodable_dead_letter(
        self, browsing, background_tasks
    ):
        # A delivery the browse took but never tracked would be stranded
        # unacked on the pooled channel; tracked, the cleanup hands it back.
        await browsing.generator.aclose()
        await expect_cleanup(background_tasks)

        browsing.undecodable.nack.assert_awaited_once_with(requeue=True)
