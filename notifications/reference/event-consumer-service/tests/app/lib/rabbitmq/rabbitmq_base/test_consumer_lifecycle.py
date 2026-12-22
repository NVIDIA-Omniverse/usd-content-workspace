# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import gc
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock

import aio_pika
import pytest
import pytest_asyncio

from app.config import settings as _settings_module
from app.lib.rabbitmq import consumer_start, rabbitmq_base
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.consumer_liveness import PUMP_CONSUMER_TAG
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT, record_text
from tests.fixtures.gated_consume import (
    FIRST_READ_CANCELS,
    GatedPumpedQueue,
    a_delivery,
    close_a_loop_holding_its_consumer,
    end_task,
    late_delivery_witness,
    settle_reclaims,
    within_deadline,
)


@pytest_asyncio.fixture
async def started_buffer():
    """
    A consumer started through the real ``_start_consuming_from_queue``: the
    gated queue whose ``deliver`` is the real callback, and the buffer it
    feeds.
    """
    queue = GatedPumpedQueue("event-queue:delivery-callback-qid")
    queue.open_gate()
    messages_queue, _tag = await RabbitMQBase._start_consuming_from_queue(queue)
    return SimpleNamespace(queue=queue, messages_queue=messages_queue)


@pytest.mark.asyncio
class TestStartConsumingFromQueueDeliveryCallback:
    """
    The delivery callback buffers a delivery until the buffer is sealed, and
    from then on nacks it with requeue instead (issue b.sb5).

    Nothing reads a sealed buffer: it has been drained. A delivery buffered
    after that would stay unacknowledged until the channel closed.
    """

    async def test_buffers_a_delivery_while_unsealed(self, started_buffer):
        delivery = a_delivery()

        await started_buffer.queue.deliver(delivery)

        assert started_buffer.messages_queue.get_nowait() is delivery

    async def test_does_not_settle_a_delivery_while_unsealed(self, started_buffer):
        delivery = a_delivery()

        await started_buffer.queue.deliver(delivery)

        delivery.nack.assert_not_awaited()

    async def test_nacks_a_delivery_with_requeue_once_sealed(self, started_buffer):
        delivery = a_delivery()
        started_buffer.messages_queue.seal()

        await started_buffer.queue.deliver(delivery)

        delivery.nack.assert_awaited_once_with(requeue=True)

    async def test_does_not_buffer_a_delivery_once_sealed(self, started_buffer):
        started_buffer.messages_queue.seal()

        await started_buffer.queue.deliver(a_delivery())

        assert started_buffer.messages_queue.empty()

    async def test_never_acks_a_delivery_once_sealed(self, started_buffer):
        delivery = a_delivery()
        started_buffer.messages_queue.seal()

        await started_buffer.queue.deliver(delivery)

        delivery.ack.assert_not_awaited()


@pytest_asyncio.fixture
async def sealed_nack_failure_records(started_buffer, caplog):
    """
    The module's records when the sealed callback's nack raises an exception
    whose text is a sentinel. The callback itself must not raise.
    """
    delivery = a_delivery()
    delivery.nack.side_effect = Exception(SENTINEL_EXCEPTION_TEXT)
    started_buffer.messages_queue.seal()

    await started_buffer.queue.deliver(delivery)

    return [r for r in caplog.records if r.name == rabbitmq_base.logger.name]


@pytest.mark.asyncio
class TestStartConsumingFromQueueDeliveryCallbackNackFailure:
    async def test_logs_the_failed_nack_once_at_error(
        self, sealed_nack_failure_records
    ):
        assert [(r.levelno, r.getMessage()) for r in sealed_nack_failure_records] == [
            (
                logging.ERROR,
                "Failed to nack a delivery that arrived after its buffer was drained",
            )
        ]

    async def test_the_failed_nack_log_holds_no_exception_text(
        self, sealed_nack_failure_records
    ):
        (record,) = sealed_nack_failure_records

        assert SENTINEL_EXCEPTION_TEXT not in record_text(record)


@pytest.mark.asyncio
class TestStartConsumingFromQueue:
    async def test_returns_messages_queue_and_consumer_tag(self):
        # Create a simple mock queue
        mock_queue_instance = MagicMock(spec=aio_pika.abc.AbstractQueue)

        # noinspection PyUnusedLocal
        async def mock_consume(callback, **kwargs):
            return "test-consumer-tag"

        mock_queue_instance.consume = mock_consume

        messages_queue, consumer_tag = await RabbitMQBase._start_consuming_from_queue(
            mock_queue_instance
        )

        assert consumer_tag == "test-consumer-tag"
        assert isinstance(messages_queue, asyncio.Queue)

    async def test_passes_no_consume_arguments(self):
        """
        No ``arguments`` are sent with ``basic.consume`` (issue b.9gj).

        The service used to pass ``x-consumer-timeout`` here. RabbitMQ
        accepts the consumer acknowledgement timeout only as a queue
        argument, as the ``consumer-timeout`` policy key, or in the server
        config -- a ``basic.consume`` argument is silently ignored, so that
        argument bought nothing while reading as if hung clients were
        bounded (the broker's 30-minute default applied instead). The real
        lever now lives in the chart's queue-policy hook.
        """
        mock_queue_instance = MagicMock(spec=aio_pika.abc.AbstractQueue)
        consume_args = {}

        # noinspection PyUnusedLocal
        async def mock_consume(callback, **kwargs):
            consume_args.update(kwargs)
            return "test-consumer-tag"

        mock_queue_instance.consume = mock_consume

        await RabbitMQBase._start_consuming_from_queue(mock_queue_instance)

        assert consume_args == {}


# The broker name of the queue the consumer-start tests consume from.
_STARTING_QUEUE_NAME = "event-queue:consumer-start-qid"


async def _cancel_as_the_consume_completes(caller, queue):
    """
    The ConsumeOk arrives and the stream is cancelled in the same loop turn.

    Before the fix the consume ran inside the caller, so the caller was
    cancelled with its awaited result already in hand: asyncio threw the
    ``CancelledError`` in and the consumer tag was lost, while the broker kept
    the consumer. That orphan was reproduced off-broker and is the likeliest
    cause of the failed predev reconnect runs, though their logs have not
    confirmed it.
    """
    queue.open_gate()
    caller.cancel()


async def _cancel_once_the_consume_has_returned(caller, queue):
    """
    The stream is cancelled after the consume returned its tag but before the
    caller resumed to receive it.
    """
    queue.open_gate()
    await within_deadline(queue.returned.wait(), "the consume did not return")
    caller.cancel()


@pytest.fixture(
    params=[_cancel_as_the_consume_completes, _cancel_once_the_consume_has_returned],
    ids=["as_the_consume_completes", "once_the_consume_has_returned"],
)
def cancel_around_the_consume_ok(request):
    return request.param


@pytest.mark.asyncio
class TestStartConsumingFromQueueCancelledAroundTheConsumeOk:
    """
    A caller cancelled as its consumer's ConsumeOk lands leaves no consumer
    behind (issue b.sb5).

    The consumer the ``basic.consume`` registered is cancelled, and a delivery
    the broker sent it before the cancel took effect is requeued rather than
    stranded unacknowledged on the channel.
    """

    @pytest_asyncio.fixture
    async def cancelled_start(self, cancel_around_the_consume_ok):
        queue = GatedPumpedQueue(_STARTING_QUEUE_NAME)
        delivery = a_delivery()
        queue.deliver_during_cancel(delivery)
        caller = asyncio.ensure_future(RabbitMQBase._start_consuming_from_queue(queue))
        await within_deadline(queue.consuming.wait(), "the consume was not called")

        await cancel_around_the_consume_ok(caller, queue)
        await end_task(caller, "the cancelled caller did not end")
        await settle_reclaims()

        return SimpleNamespace(caller=caller, queue=queue, delivery=delivery)

    async def test_the_caller_is_cancelled(self, cancelled_start):
        # Guards the tests below: a caller that returned its tag would make
        # them about an ordinary start.
        assert cancelled_start.caller.cancelled()

    async def test_the_consumer_the_start_registered_is_cancelled(
        self, cancelled_start
    ):
        cancelled_start.queue.cancel.assert_awaited_once_with(PUMP_CONSUMER_TAG)

    async def test_a_delivery_arriving_during_the_cancel_is_requeued(
        self, cancelled_start
    ):
        cancelled_start.delivery.nack.assert_awaited_once_with(requeue=True)

    async def test_that_delivery_is_never_acked(self, cancelled_start):
        cancelled_start.delivery.ack.assert_not_awaited()


@pytest.mark.asyncio
class TestStartConsumingFromQueueCancelledWhileTheConsumeIsInFlight:
    """
    A caller cancelled while its ``basic.consume`` is still in flight is
    released at once, and the RPC runs on (issue b.sb5).

    Cancelling the RPC instead would make aiormq close the whole pool channel,
    ending every other stream packed on it, so the start must not pass the
    cancellation on. The consumer the RPC registers once it completes is
    cancelled.
    """

    @pytest_asyncio.fixture
    async def cancelled_in_flight(self):
        queue = GatedPumpedQueue(_STARTING_QUEUE_NAME)
        caller = asyncio.ensure_future(RabbitMQBase._start_consuming_from_queue(queue))
        await within_deadline(queue.consuming.wait(), "the consume was not called")

        caller.cancel()
        # The gate is still closed here, so this returning is what pins "the
        # caller is released at once": a start that waited for the RPC would
        # never end, and the hang guard would fail the fixture.
        await end_task(caller, "the caller did not end while the consume was pending")
        queue.open_gate()
        await settle_reclaims()

        return SimpleNamespace(caller=caller, queue=queue)

    async def test_the_caller_ends_cancelled(self, cancelled_in_flight):
        assert cancelled_in_flight.caller.cancelled()

    async def test_the_consume_is_not_cancelled(self, cancelled_in_flight):
        assert cancelled_in_flight.queue.consume_cancelled is False

    async def test_the_consumer_is_cancelled_once_the_consume_completes(
        self, cancelled_in_flight
    ):
        cancelled_in_flight.queue.cancel.assert_awaited_once_with(PUMP_CONSUMER_TAG)


@pytest_asyncio.fixture
async def loop_exception_reports():
    """
    Everything reported to the running loop's exception handler during a test.

    asyncio reports there a task whose exception nobody retrieved, when the
    task is freed, and, from Python 3.14, the failure of a shielded future
    whose awaiter was cancelled.
    """
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    reports = []
    loop.set_exception_handler(lambda _loop, context: reports.append(context))
    yield reports
    loop.set_exception_handler(previous)


async def _fail_a_start_after_its_caller_was_cancelled(failure):
    """
    Cancel a caller while its consume is in flight, then fail the consume.

    The caller task is not returned, and the reclaim has finished, so once
    this returns nothing holds the start task and a ``gc.collect()`` frees
    it. That is when asyncio reports an exception nobody retrieved.
    """
    queue = GatedPumpedQueue(_STARTING_QUEUE_NAME)
    caller = asyncio.ensure_future(RabbitMQBase._start_consuming_from_queue(queue))
    await within_deadline(queue.consuming.wait(), "the consume was not called")

    caller.cancel()
    await end_task(caller, "the caller did not end while the consume was pending")
    queue.open_gate(failure=failure)
    await settle_reclaims()

    return SimpleNamespace(caller_cancelled=caller.cancelled(), cancel=queue.cancel)


@pytest.mark.asyncio
class TestStartConsumingFromQueueFailingAfterItsCallerWasCancelled:
    """
    A ``basic.consume`` that fails after its caller was cancelled registered no
    consumer, so there is nothing to reclaim and nothing to report
    (issue b.sb5).
    """

    @pytest_asyncio.fixture
    async def failed_start(self, loop_exception_reports):
        outcome = await _fail_a_start_after_its_caller_was_cancelled(
            RuntimeError("the consume failed")
        )
        gc.collect()
        outcome.reports = loop_exception_reports
        return outcome

    async def test_no_consumer_cancel_is_attempted(self, failed_start):
        failed_start.cancel.assert_not_awaited()

    async def test_the_failure_is_never_reported_as_unhandled(self, failed_start):
        assert failed_start.reports == []

    async def test_the_caller_still_ends_cancelled(self, failed_start):
        # The cancellation propagates unwrapped, not as the consume's error.
        assert failed_start.caller_cancelled


@pytest.mark.asyncio
class TestStartConsumingFromQueueWithoutACancel:
    """
    A start nobody cancels is unchanged by the reclaim (issue b.sb5): it
    returns its tag or raises the consume's own error, and hands nothing to a
    reclaim.
    """

    @pytest.fixture
    def reclaim_after_cancel(self, mocker):
        return mocker.patch.object(consumer_start, "reclaim_after_cancel")

    async def test_a_started_consumer_schedules_no_reclaim(self, reclaim_after_cancel):
        queue = GatedPumpedQueue(_STARTING_QUEUE_NAME)
        queue.open_gate()

        await RabbitMQBase._start_consuming_from_queue(queue)

        reclaim_after_cancel.assert_not_called()

    async def test_a_failed_start_raises_the_consume_error_itself(self):
        failure = RuntimeError("the consume failed")
        queue = GatedPumpedQueue(_STARTING_QUEUE_NAME)
        queue.open_gate(failure=failure)

        with pytest.raises(RuntimeError) as raised:
            await RabbitMQBase._start_consuming_from_queue(queue)

        assert raised.value is failure

    async def test_a_failed_start_schedules_no_reclaim(self, reclaim_after_cancel):
        queue = GatedPumpedQueue(_STARTING_QUEUE_NAME)
        queue.open_gate(failure=RuntimeError("the consume failed"))

        with pytest.raises(RuntimeError):
            await RabbitMQBase._start_consuming_from_queue(queue)

        reclaim_after_cancel.assert_not_called()


async def _authorize_everything(_message):
    return True


def _delayed_ack_loop(queue, on_cleanup_complete):
    return RabbitMQBase._consume_with_delayed_acks(
        queue, _authorize_everything, on_cleanup_complete=on_cleanup_complete
    )


def _client_ack_loop(queue, on_cleanup_complete):
    return RabbitMQBase._consume_with_client_acks(
        queue,
        _authorize_everything,
        AckTracker(),
        on_cleanup_complete=on_cleanup_complete,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "open_loop",
    [_delayed_ack_loop, _client_ack_loop],
    ids=["delayed_acks", "client_acks"],
)
@FIRST_READ_CANCELS
class TestConsumeLoopCancelledAsItsConsumerStarts:
    """
    A consume loop cancelled around its consumer's ConsumeOk, before the loop
    holds the tag, ends with its consumer cancelled exactly once
    (issue b.sb5).

    The loop never holds the tag, so its own cleanup cancels nothing; the
    reclaim its start hands the consumer to does. A second cancel from the
    loop would mean the two disagree about who owns the consumer.
    """

    @pytest_asyncio.fixture
    async def cancelled_loop(self, open_loop, cancel_the_first_read, mocker):
        queue = GatedPumpedQueue(_STARTING_QUEUE_NAME)
        incarnation = mocker.spy(RabbitMQBase, "_channel_incarnation")
        cleaned_up = asyncio.Event()
        on_cleanup_complete = AsyncMock(side_effect=lambda: cleaned_up.set())

        read = await cancel_the_first_read(open_loop(queue, on_cleanup_complete), queue)
        await within_deadline(cleaned_up.wait(), "the loop's cleanup did not finish")
        await settle_reclaims()

        return SimpleNamespace(
            read=read,
            queue=queue,
            incarnation=incarnation,
            on_cleanup_complete=on_cleanup_complete,
        )

    async def test_the_loop_never_resumed_with_the_tag(self, cancelled_loop):
        # Guards the tests below: a loop that resumed would hold the tag and
        # cancel the consumer itself, which is the ordinary in-hand case.
        cancelled_loop.incarnation.assert_not_called()

    async def test_the_read_ends_cancelled(self, cancelled_loop):
        assert cancelled_loop.read.cancelled()

    async def test_the_consumer_is_cancelled_exactly_once(self, cancelled_loop):
        cancelled_loop.queue.cancel.assert_awaited_once_with(PUMP_CONSUMER_TAG)

    async def test_the_loop_still_completes_its_cleanup_once(self, cancelled_loop):
        # on_cleanup_complete is what returns the caller's pool channel.
        cancelled_loop.on_cleanup_complete.assert_awaited_once()


# The body every surface parses into an event the loop yields.
_EVENT_BODY = b'{"a": "b"}'


@pytest.mark.asyncio
class TestStartConsumingFromQueueReclaimMeetingALateDelivery:
    """
    A delivery that reaches the callback after the reclaim drained the buffer
    is still settled, exactly once, with a requeue (issue b.sb5).

    aiormq hands each delivery over through two scheduled tasks, so one the
    broker sent just ahead of its CancelOk arrives a few loop turns after the
    reclaim's ``basic.cancel`` returned. Nothing reads the buffer by then, so
    a delivery buffered there would stay unacknowledged until the channel
    closed: an event a token reconnect never sees.
    """

    @pytest_asyncio.fixture
    async def reclaimed(self, mocker):
        queue = GatedPumpedQueue(_STARTING_QUEUE_NAME)
        drains_at_arrival = late_delivery_witness(queue, mocker)
        buffered = a_delivery(delivery_tag=1)
        late = a_delivery(delivery_tag=2)
        queue.deliver_during_cancel(buffered)
        queue.deliver_late_during_cancel(late)
        caller = asyncio.ensure_future(RabbitMQBase._start_consuming_from_queue(queue))
        await within_deadline(queue.consuming.wait(), "the consume was not called")

        await _cancel_as_the_consume_completes(caller, queue)
        await end_task(caller, "the cancelled caller did not end")
        await settle_reclaims()
        await queue.settle_late_deliveries()

        return SimpleNamespace(
            drains_at_arrival=drains_at_arrival, buffered=buffered, late=late
        )

    async def test_the_late_delivery_arrives_after_the_drain(self, reclaimed):
        # Guards the tests below: an arrival before the drain is settled by
        # the drain itself, which is not the case under test.
        assert reclaimed.drains_at_arrival == [1]

    async def test_the_late_delivery_is_nacked_with_requeue_once(self, reclaimed):
        reclaimed.late.nack.assert_awaited_once_with(requeue=True)

    async def test_the_late_delivery_is_never_acked(self, reclaimed):
        reclaimed.late.ack.assert_not_awaited()

    async def test_the_buffered_delivery_is_nacked_only_once(self, reclaimed):
        reclaimed.buffered.nack.assert_awaited_once_with(requeue=True)


def _event_delivery(delivery_tag):
    message = a_delivery(delivery_tag)
    message.body = _EVENT_BODY
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "open_loop",
    [_delayed_ack_loop, _client_ack_loop],
    ids=["delayed_acks", "client_acks"],
)
class TestConsumeLoopCleanupMeetingALateDelivery:
    """
    A delivery that reaches the callback after a consume loop's own cleanup
    drained the buffer is still settled, exactly once, with a requeue
    (issue b.sb5).

    This is the ordinary end of every stream: the client goes away, and the
    loop's cleanup cancels the consumer and drains the buffer. A delivery the
    broker sent just ahead of the CancelOk reaches the callback a few loop
    turns later, through aiormq's two scheduled hand-overs.
    """

    @pytest_asyncio.fixture
    async def cleaned_up_loop(self, open_loop, mocker):
        # The yielded delivery must stay pending, so the delayed-ack loop's
        # cleanup is what settles it.
        mocker.patch.object(
            _settings_module.settings, "server_ack_delay_seconds", 999.0
        )
        queue = GatedPumpedQueue(_STARTING_QUEUE_NAME)
        drains_at_arrival = late_delivery_witness(queue, mocker)
        yielded = _event_delivery(delivery_tag=1)
        buffered = a_delivery(delivery_tag=2)
        late = a_delivery(delivery_tag=3)
        queue.deliver_during_cancel(buffered)
        queue.deliver_late_during_cancel(late)
        cleaned_up = asyncio.Event()
        on_cleanup_complete = AsyncMock(side_effect=lambda: cleaned_up.set())

        await close_a_loop_holding_its_consumer(
            open_loop(queue, on_cleanup_complete), queue, yielded
        )
        await within_deadline(cleaned_up.wait(), "the loop's cleanup did not finish")
        await queue.settle_late_deliveries()

        return SimpleNamespace(
            drains_at_arrival=drains_at_arrival,
            yielded=yielded,
            buffered=buffered,
            late=late,
        )

    async def test_the_late_delivery_arrives_after_the_drain(self, cleaned_up_loop):
        # Guards the tests below: an arrival before the drain is settled by
        # the drain itself, which is not the case under test.
        assert cleaned_up_loop.drains_at_arrival == [1]

    async def test_the_late_delivery_is_nacked_with_requeue_once(self, cleaned_up_loop):
        cleaned_up_loop.late.nack.assert_awaited_once_with(requeue=True)

    async def test_the_late_delivery_is_never_acked(self, cleaned_up_loop):
        cleaned_up_loop.late.ack.assert_not_awaited()

    async def test_the_buffered_delivery_is_nacked_only_once(self, cleaned_up_loop):
        cleaned_up_loop.buffered.nack.assert_awaited_once_with(requeue=True)

    async def test_the_yielded_delivery_is_requeued_as_failed_only_once(
        self, cleaned_up_loop
    ):
        # The client received it, so the cleanup returns it with a reject,
        # which spends one unit of its delivery limit.
        cleaned_up_loop.yielded.reject.assert_awaited_once_with(requeue=True)

    async def test_the_yielded_delivery_is_never_nacked(self, cleaned_up_loop):
        cleaned_up_loop.yielded.nack.assert_not_awaited()
