# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for how the dead-letter browse loop ends: consumer loss, a shutdown
race, and a channel the broker has killed. No gRPC server is spun up (that is
the integration Subtask).
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from notification_common.errors.errors import QueueNotFoundError

from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.consumer_liveness import (
    CONSUMER_LOSS_TIMEOUT_S,
    LIVENESS_QUEUE_NAME,
    PUMP_CONSUMER_TAG,
    cancel_while_polling,
    close_connector_on_dequeue,
    drain,
    drain_while_shutting_down,
    expect_cleanup,
    expect_terminal_error,
)
from tests.fixtures.dead_channel import dead_channel_failures, unrelated_failures


@pytest.mark.asyncio
class TestBrowseWithClientAcksConsumerLoss:
    """
    A broker-cancelled consumer ends the DLQ browse stream (issue b.9gj).

    The browse loop shares the durable consume loops' defect and their fix:
    without the liveness poll it blocked forever on ``messages_queue.get()``
    while the operator's browse stream reported healthy against a DLQ nothing
    was attached to. The cases mirror ``TestConsumerLoss`` in
    ``rabbitmq_base/test_consumer_loss.py``; the two modules cannot import
    each other, so this arm is kept in place rather than parameterized across
    all three.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def not_closing(self):
        DeadLetterConsumer.connector.closing = False

    @pytest_asyncio.fixture
    async def browsing(
        self, mock_consume_boundary, cancellable_queue, dead_lettered_message
    ):
        """
        A live browse stream that has already yielded, with its copy in flight.

        A cleanup assertion about the outstanding DLQ copy is vacuous unless
        there IS one outstanding, and every case here turns on what happens to
        it.
        """
        generator = DeadLetterConsumer._browse_with_client_acks(
            cancellable_queue, AckTracker()
        )
        mock_consume_boundary.put_nowait(dead_lettered_message)
        record = await anext(generator)

        yield SimpleNamespace(
            generator=generator,
            queue=cancellable_queue,
            channel=cancellable_queue.channel,
            message=dead_lettered_message,
            record=record,
        )

    async def test_the_stream_ends_with_a_reconnect_signal_on_a_broker_cancel(
        self, browsing, fast_liveness_poll, queue_exists
    ):
        browsing.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(browsing.generator, ConsumerCancelledError)

    async def test_the_stream_ends_with_not_found_when_the_dlq_was_deleted(
        self, browsing, fast_liveness_poll, queue_deleted
    ):
        browsing.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(browsing.generator, QueueNotFoundError)

    async def test_cleanup_skips_the_consumer_cancel(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        browsing.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(browsing.generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        DeadLetterConsumer._cancel_queue_consumer.assert_not_awaited()

    async def test_cleanup_nacks_the_in_flight_dlq_copy_on_a_live_channel(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        # A per-consumer cancel on a channel that is still OPEN requeues
        # NOTHING, so the DLQ copy is still ours to hand back -- and a
        # dead-lettered message stranded unacked is one an operator can never
        # browse again on this channel.
        browsing.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(browsing.generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        browsing.message.nack.assert_awaited_once_with(requeue=True)

    async def test_cleanup_skips_the_nacks_when_the_channel_was_closed(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The broker requeued the DLQ copy when it killed the channel, so the
        # nack is a guaranteed failure rather than a safeguard against loss.
        browsing.channel.kill()

        await expect_terminal_error(browsing.generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        browsing.message.nack.assert_not_awaited()

    async def test_cleanup_skips_the_nacks_when_the_channel_reopened_underneath(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The browse loop pins its channel incarnation at consume start for the
        # same reason the durable loops do: an ack-timeout kill or any other
        # channel-fatal fault is followed by an in-place aio-pika reopen well
        # inside one liveness poll, so the wrapper reads open again by the time
        # anything looks. Without the incarnation the DLQ copy would be nacked
        # against a dead underlay.
        browsing.channel.kill()
        browsing.channel.reopen()

        await expect_terminal_error(browsing.generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        browsing.message.nack.assert_not_awaited()

    async def test_cleanup_skips_the_nacks_when_the_dlq_is_gone(
        self, browsing, fast_liveness_poll, queue_deleted, background_tasks
    ):
        browsing.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(browsing.generator, QueueNotFoundError)
        await expect_cleanup(background_tasks)

        browsing.message.nack.assert_not_awaited()

    async def test_cleanup_still_releases_the_browse_channel(
        self,
        mock_consume_boundary,
        cancellable_queue,
        fast_liveness_poll,
        queue_exists,
        dead_lettered_message,
        background_tasks,
    ):
        # ``browse`` returns its durable-pool checkout from this callback, so
        # skipping it would trade a zombie stream for a leaked channel.
        on_cleanup = AsyncMock()
        generator = DeadLetterConsumer._browse_with_client_acks(
            cancellable_queue, AckTracker(), on_cleanup_complete=on_cleanup
        )
        mock_consume_boundary.put_nowait(dead_lettered_message)
        await anext(generator)
        cancellable_queue.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        on_cleanup.assert_awaited_once()

    async def test_normal_close_still_cancels_the_consumer(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The control for the skips above: with the consumer still alive, an
        # ordinary browse teardown takes the unchanged path.
        await browsing.generator.aclose()
        await expect_cleanup(background_tasks)

        DeadLetterConsumer._cancel_queue_consumer.assert_awaited_once()

    async def test_a_browse_cancelled_mid_poll_is_not_consumer_loss(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        # An operator closing a quiet browse stream ends it exactly this way.
        # The consumer is alive, so cleanup owes the broker a real
        # basic.cancel.
        await cancel_while_polling(browsing.generator)
        await expect_cleanup(background_tasks)

        DeadLetterConsumer._cancel_queue_consumer.assert_awaited_once()

    async def test_a_browse_cancelled_mid_poll_still_releases_the_channel(
        self,
        mock_consume_boundary,
        cancellable_queue,
        fast_liveness_poll,
        queue_exists,
        dead_lettered_message,
        background_tasks,
    ):
        on_cleanup = AsyncMock()
        generator = DeadLetterConsumer._browse_with_client_acks(
            cancellable_queue, AckTracker(), on_cleanup_complete=on_cleanup
        )
        mock_consume_boundary.put_nowait(dead_lettered_message)
        await anext(generator)

        await cancel_while_polling(generator)
        await expect_cleanup(background_tasks)

        on_cleanup.assert_awaited_once()

    async def test_a_browse_cancelled_mid_poll_reports_only_the_cancellation(
        self, browsing, fast_liveness_poll, queue_exists
    ):
        # The caller must see its own CancelledError, not a
        # ConsumerCancelledError manufactured by a poll that happened to be in
        # flight.
        step = await cancel_while_polling(browsing.generator)

        assert step.cancelled()


@pytest.mark.asyncio
class TestBrowseWithClientAcksShutdownRace:
    """
    A pod rollout that lands on an idle browse stream ends it cleanly.

    The browse loop shares this race with the durable consume loops: the
    connector can start closing while the loop is parked in the idle wait, or
    while the liveness check is mid-classification. Neither is a zombie
    consumer, so neither may reach the operator as an INTERNAL. Mirrors
    ``TestConsumerLossRacedByShutdown`` in
    ``rabbitmq_base/test_consumer_loss.py``; the two modules cannot import
    each other, so this arm is kept in place.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def not_closing(self):
        DeadLetterConsumer.connector.closing = False

    @pytest_asyncio.fixture
    async def browsing(
        self, mock_consume_boundary, cancellable_queue, dead_lettered_message
    ):
        """A live browse stream that has already yielded, with its copy in flight."""
        generator = DeadLetterConsumer._browse_with_client_acks(
            cancellable_queue, AckTracker()
        )
        mock_consume_boundary.put_nowait(dead_lettered_message)
        record = await anext(generator)

        yield SimpleNamespace(
            generator=generator, message=dead_lettered_message, record=record
        )

    @pytest.fixture(params=["broker cancel", "dlq deleted"])
    def lost_while_shutting_down(self, request, browsing, mocker):
        """
        The liveness check raises just as the connector goes into shutdown.

        Patched at ``_next_message`` because the flip has to land INSIDE the
        call: were the connector already closing, the loop's top-of-loop check
        would return before the check ever ran.
        """
        if request.param == "broker cancel":
            error = ConsumerCancelledError(LIVENESS_QUEUE_NAME, channel_closed=False)
        else:
            error = QueueNotFoundError(queue_name=LIVENESS_QUEUE_NAME)

        async def raise_as_shutdown_begins(*_args):
            DeadLetterConsumer.connector.closing = True
            raise error

        return mocker.patch.object(
            RabbitMQBase,
            "_next_message",
            new_callable=AsyncMock,
            side_effect=raise_as_shutdown_begins,
        )

    async def test_an_idle_browse_ends_without_an_error(
        self, browsing, fast_liveness_poll, queue_exists
    ):
        records = await drain_while_shutting_down(
            browsing.generator, DeadLetterConsumer.connector
        )

        assert records == []

    async def test_an_idle_shutdown_still_cancels_the_consumer(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        await drain_while_shutting_down(
            browsing.generator, DeadLetterConsumer.connector
        )
        await expect_cleanup(background_tasks)

        DeadLetterConsumer._cancel_queue_consumer.assert_awaited_once()

    async def test_an_idle_shutdown_still_nacks_the_in_flight_dlq_copy(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        # A dead-lettered message left unacked on shutdown is one no operator
        # can browse again until the broker's ack timeout releases it.
        await drain_while_shutting_down(
            browsing.generator, DeadLetterConsumer.connector
        )
        await expect_cleanup(background_tasks)

        browsing.message.nack.assert_awaited_once_with(requeue=True)

    async def test_a_consumer_loss_raced_by_shutdown_is_not_surfaced(
        self, browsing, lost_while_shutting_down
    ):
        records = [record async for record in browsing.generator]

        assert records == []

    async def test_a_consumer_loss_raced_by_shutdown_still_cancels_the_consumer(
        self, browsing, lost_while_shutting_down, background_tasks
    ):
        [record async for record in browsing.generator]
        await expect_cleanup(background_tasks)

        DeadLetterConsumer._cancel_queue_consumer.assert_awaited_once()

    async def test_a_consumer_loss_raced_by_shutdown_still_nacks(
        self, browsing, lost_while_shutting_down, background_tasks
    ):
        [record async for record in browsing.generator]
        await expect_cleanup(background_tasks)

        browsing.message.nack.assert_awaited_once_with(requeue=True)


@pytest.mark.asyncio
class TestBrowseCleanupOnAMarkedTracker:
    """
    A tracker marked dead narrows the BROWSE loop's cleanup too (issues
    b.qsa, b.xr7).

    The DLQ browse has the same merge-of-settles shape as the durable
    consume-with-acks stream: a REPLAY / DISCARD / LEAVE that settles against
    a channel the broker has killed fails on the settle side of the
    servicer's merge, ahead of this loop's next idle liveness poll. THIS
    session's tracker (``browse`` hands out one per session) marks itself at
    that failing settle, and the merge then tears this generator down with
    ``consumer_lost_exc`` still None. Mirrors
    ``TestClientAckLoopCleanupOnAMarkedTracker`` in
    ``rabbitmq_base/test_client_ack_loop.py``; the two modules cannot import
    each other, so this arm is kept in place.

    These arms mark the tracker and then close the generator with
    ``aclose()``, which pins how the cleanup reads the verdict, not the
    order production reaches it in. The production order -- an action
    failing while this loop is waiting on its next dead-letter -- is pinned
    end to end by ``TestASettleSideChannelDeathNarrowsTheEventSideCleanup``
    in ``tests/app/grpc/event_consumer_servicer/test_pending_read_cleanup.py``.
    """

    @pytest_asyncio.fixture(autouse=True)
    async def not_closing(self):
        DeadLetterConsumer.connector.closing = False

    @pytest_asyncio.fixture
    async def browsing(
        self, mock_consume_boundary, cancellable_queue, dead_lettered_message
    ):
        """
        A live browse stream that has already yielded, with its DLQ copy in
        flight and the session tracker exposed.

        The tracker is the seam under test, so it is built here rather than
        inline in the generator call as the neighbouring fixtures do.
        """
        tracker = AckTracker()
        generator = DeadLetterConsumer._browse_with_client_acks(
            cancellable_queue, tracker
        )
        mock_consume_boundary.put_nowait(dead_lettered_message)
        record = await anext(generator)

        yield SimpleNamespace(
            generator=generator,
            tracker=tracker,
            message=dead_lettered_message,
            record=record,
        )

    async def test_cleanup_skips_the_consumer_cancel(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        browsing.tracker.mark_channel_dead()

        await browsing.generator.aclose()
        await expect_cleanup(background_tasks)

        DeadLetterConsumer._cancel_queue_consumer.assert_not_awaited()

    async def test_cleanup_skips_the_nack_of_the_in_flight_dlq_copy(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The broker requeued the DLQ copy when it closed the channel, so the
        # LEAVE-semantics nack here is a guaranteed failure rather than the
        # safeguard against loss it is on a live channel.
        browsing.tracker.mark_channel_dead()

        await browsing.generator.aclose()
        await expect_cleanup(background_tasks)

        browsing.message.nack.assert_not_awaited()

    async def test_cleanup_skips_the_prefetched_nacks(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        browsing.tracker.mark_channel_dead()

        await browsing.generator.aclose()
        await expect_cleanup(background_tasks)

        DeadLetterConsumer._nack_prefetched_messages.assert_not_awaited()

    async def test_cleanup_still_releases_the_browse_channel(
        self,
        mock_consume_boundary,
        cancellable_queue,
        fast_liveness_poll,
        queue_exists,
        dead_lettered_message,
        background_tasks,
    ):
        # ``browse`` returns its durable-pool checkout from this callback, so
        # a narrowing that also skipped it would leak a channel per incident.
        tracker = AckTracker()
        on_cleanup = AsyncMock()
        generator = DeadLetterConsumer._browse_with_client_acks(
            cancellable_queue, tracker, on_cleanup_complete=on_cleanup
        )
        mock_consume_boundary.put_nowait(dead_lettered_message)
        await anext(generator)
        tracker.mark_channel_dead()

        await generator.aclose()
        await expect_cleanup(background_tasks)

        on_cleanup.assert_awaited_once()

    async def test_an_unmarked_tracker_still_cancels_the_consumer(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The control arm: same teardown, tracker left alone, full cleanup.
        await browsing.generator.aclose()
        await expect_cleanup(background_tasks)

        DeadLetterConsumer._cancel_queue_consumer.assert_awaited_once()

    async def test_an_unmarked_tracker_still_nacks_the_in_flight_dlq_copy(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        await browsing.generator.aclose()
        await expect_cleanup(background_tasks)

        browsing.message.nack.assert_awaited_once_with(requeue=True)

    async def test_a_mark_landing_after_the_generator_closed_still_counts(
        self, browsing, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The verdict is read inside the cleanup task, not captured when the
        # task is scheduled: the generator's finally reaches
        # ``create_task(_cleanup())`` and returns before the task body runs.
        # A DLQ action that fails at the same moment the browse is torn down
        # for another reason marks the tracker in exactly that window.
        await browsing.generator.aclose()
        browsing.tracker.mark_channel_dead()

        await expect_cleanup(background_tasks)

        browsing.message.nack.assert_not_awaited()


@pytest.fixture
def shutdown_on_second_dequeue(mock_consume_boundary, mocker):
    """The first DLQ copy stays in flight; the second meets a shutdown."""
    return close_connector_on_dequeue(
        mock_consume_boundary, DeadLetterConsumer.connector, mocker
    )


@pytest_asyncio.fixture
async def browse_shutdown_nack_failure(
    shutdown_on_second_dequeue,
    cancellable_queue,
    make_dead_lettered_message,
    background_tasks,
):
    """
    Run a browse into a shutdown whose nack of the dequeued copy raises.

    A third copy stays buffered behind the failing one, so a healthy
    cleanup would owe it a drain as well as the in-flight copy a nack.

    :returns: A callable taking the injected failure and returning what the
        browse did with it, once the cleanup task has finished.
    """

    async def _run(failure):
        in_flight = make_dead_lettered_message(delivery_tag=1)
        at_shutdown = make_dead_lettered_message(delivery_tag=2)
        at_shutdown.nack.side_effect = failure
        buffered = make_dead_lettered_message(delivery_tag=3)
        for message in (in_flight, at_shutdown, buffered):
            shutdown_on_second_dequeue.put_nowait(message)
        on_cleanup = AsyncMock()
        generator = DeadLetterConsumer._browse_with_client_acks(
            cancellable_queue, AckTracker(), on_cleanup_complete=on_cleanup
        )

        await anext(generator)
        remaining = await asyncio.wait_for(
            drain(generator), timeout=CONSUMER_LOSS_TIMEOUT_S
        )
        await expect_cleanup(background_tasks)

        return SimpleNamespace(
            remaining=remaining, in_flight=in_flight, on_cleanup=on_cleanup
        )

    return _run


@pytest.mark.asyncio
class TestBrowseShutdownNackOnADeadChannel:
    """
    A shutdown nack that finds the DLQ browse's channel dead ends the browse
    cleanly but still narrows the cleanup (issue b.7yv).

    The shutdown nack is the browse loop's only broker operation of its own
    on a delivery it holds: client DLQ actions settle on the servicer's side
    of the merge instead. The connector is closing, so the operator gets no
    error, but the dead-channel error is proof the channel is gone, so the
    cancel and the nacks are skipped. Mirrors
    ``TestShutdownNackOnADeadChannel`` in
    ``rabbitmq_base/test_settle_on_a_dead_channel.py``; the two modules cannot
    import each other, so this arm is kept in place.
    """

    @dead_channel_failures
    async def test_the_browse_ends_without_an_error(
        self, browse_shutdown_nack_failure, make_failure
    ):
        browsing = await browse_shutdown_nack_failure(make_failure())

        assert browsing.remaining == []

    @dead_channel_failures
    async def test_cleanup_skips_the_consumer_cancel(
        self, browse_shutdown_nack_failure, make_failure
    ):
        await browse_shutdown_nack_failure(make_failure())

        DeadLetterConsumer._cancel_queue_consumer.assert_not_awaited()

    @dead_channel_failures
    async def test_cleanup_skips_the_nack_of_the_in_flight_dlq_copy(
        self, browse_shutdown_nack_failure, make_failure
    ):
        browsing = await browse_shutdown_nack_failure(make_failure())

        browsing.in_flight.nack.assert_not_awaited()

    @dead_channel_failures
    async def test_cleanup_skips_the_prefetched_nacks(
        self, browse_shutdown_nack_failure, make_failure
    ):
        await browse_shutdown_nack_failure(make_failure())

        DeadLetterConsumer._nack_prefetched_messages.assert_not_awaited()

    @dead_channel_failures
    async def test_cleanup_still_releases_the_browse_channel(
        self, browse_shutdown_nack_failure, make_failure
    ):
        browsing = await browse_shutdown_nack_failure(make_failure())

        browsing.on_cleanup.assert_awaited_once()

    @unrelated_failures
    async def test_another_shutdown_nack_failure_keeps_the_cleanup_whole(
        self, browse_shutdown_nack_failure, make_failure
    ):
        # The control arm: the channel is alive, so the in-flight DLQ copy
        # still has to go back on the DLQ for the next browse to find.
        browsing = await browse_shutdown_nack_failure(make_failure())

        browsing.in_flight.nack.assert_awaited_once_with(requeue=True)
