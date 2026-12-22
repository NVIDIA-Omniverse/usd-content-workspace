# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from notification_common.errors.errors import QueueNotFoundError

from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.rabbitmq_base.samples import MockAckableMessage
from tests.fixtures.consumer_liveness import (
    LIVENESS_QUEUE_NAME,
    PUMP_CONSUMER_TAG,
    cancel_while_polling,
    drain_while_shutting_down,
    expect_cleanup,
    expect_terminal_error,
)
from tests.fixtures.broker_returns import returns_of

# ---------------------------------------------------------------------------
# Consumer-liveness detection (issue b.9gj)
#
# aio-pika surfaces no notification when the broker cancels our consumer or
# kills the channel it lives on, so the consume loops poll a liveness
# predicate off their idle path. The queue/channel doubles and the shared
# fixtures built on them live in ``tests/fixtures/consumer_liveness.py`` and
# ``tests/app/lib/rabbitmq/conftest.py``, because the DLQ browse loop's tests
# need them too.
# ---------------------------------------------------------------------------


@pytest.fixture(params=["client acks", "delayed acks"])
def consume_generator(request, authz_true, no_server_acks):
    """
    Build the loop under test, over BOTH durable consume loops.

    The two differ only in who acks -- the client by delivery tag, or the
    server after a delay -- and share one consumer-loss contract, so each case
    below is written once and run against both. ``no_server_acks`` keeps the
    delayed-ack variant from acking anything mid-test; the client-ack loop
    never reads that setting.
    """

    def _make(queue, **kwargs):
        if request.param == "client acks":
            return RabbitMQBase._consume_with_client_acks(
                queue, authz_true, AckTracker(), **kwargs
            )
        return RabbitMQBase._consume_with_delayed_acks(queue, authz_true, **kwargs)

    return _make


@pytest.mark.asyncio
class TestConsumerLoss:
    """
    A consumer that dies under a live stream ends that stream (issue b.9gj).

    Before the liveness poll, nothing propagated: the loops blocked forever on
    ``messages_queue.get()`` while the client's gRPC/REST stream reported
    healthy against a queue nothing was attached to -- for ~47 hours in the
    2026-08-24 dev-cluster incident.
    """

    @pytest_asyncio.fixture
    async def streaming(self, pump_boundary, cancellable_queue, consume_generator):
        """
        A live stream that has already delivered, with its first message held.

        The delivery matters: a cleanup assertion about outstanding messages
        is vacuous unless there IS one outstanding, and every case here turns
        on what happens to it.
        """
        message = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)
        generator = consume_generator(cancellable_queue)
        pump_boundary.put_nowait(message)
        record = await anext(generator)

        yield SimpleNamespace(
            generator=generator,
            queue=cancellable_queue,
            channel=cancellable_queue.channel,
            message=message,
            record=record,
        )

    async def test_the_stream_ends_with_a_reconnect_signal_on_a_broker_cancel(
        self, streaming, fast_liveness_poll, queue_exists
    ):
        streaming.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(streaming.generator, ConsumerCancelledError)

    async def test_the_stream_ends_with_not_found_when_the_queue_was_deleted(
        self, streaming, fast_liveness_poll, queue_deleted
    ):
        # A deleted queue is a DIFFERENT client remedy from a bare consumer
        # cancel -- reprovision, not reconnect -- and the loop must carry that
        # classification out to the client rather than flattening it.
        streaming.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(streaming.generator, QueueNotFoundError)

    async def test_cleanup_skips_the_consumer_cancel(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The broker has already dropped the tag from its own registry -- that
        # absence is what the check detected -- so cancelling it is a round
        # trip that can only fail.
        streaming.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(streaming.generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        RabbitMQBase._cancel_queue_consumer.assert_not_awaited()

    async def test_cleanup_requeues_the_outstanding_delivery_on_a_live_channel(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # A per-consumer cancel on a channel that is still OPEN requeues
        # NOTHING, so the delivery is still ours to hand back. Skipping the
        # return here would send the channel back to the pool with its
        # prefetch budget permanently burned by an unacked ghost. The client
        # held it, so it goes back as a single reject that spends its
        # delivery limit.
        streaming.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(streaming.generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        streaming.message.reject.assert_awaited_once_with(requeue=True)

    async def test_cleanup_never_nacks_the_outstanding_delivery_on_a_live_channel(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        streaming.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(streaming.generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        streaming.message.nack.assert_not_awaited()

    async def test_cleanup_skips_the_returns_when_the_channel_was_closed(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The broker requeued every unacked delivery when it closed the
        # channel, so each return would be a guaranteed failure logging a
        # stack trace per in-flight message. Neither method is sent.
        streaming.channel.kill()

        await expect_terminal_error(streaming.generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        assert returns_of(streaming.message) == 0

    async def test_cleanup_skips_the_returns_when_the_channel_reopened_underneath(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The flagship ack-timeout kill, driven end to end through the loop.
        # The broker closed the channel -- requeueing the delivery -- and
        # aio-pika reopened it in place before the ~1 s poll looked, so the
        # wrapper reads open again. Returning it here aims at a tag the dead
        # incarnation took with it: one caught ChannelInvalidStateError logged
        # at ERROR per in-flight message, up to the prefetch count, every time
        # a stuck client is timed out.
        streaming.channel.kill()
        streaming.channel.reopen()

        await expect_terminal_error(streaming.generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        assert returns_of(streaming.message) == 0

    async def test_cleanup_skips_the_returns_when_the_queue_is_gone(
        self, streaming, fast_liveness_poll, queue_deleted, background_tasks
    ):
        # Every delivery outstanding against a deleted queue died with it.
        streaming.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(streaming.generator, QueueNotFoundError)
        await expect_cleanup(background_tasks)

        assert returns_of(streaming.message) == 0

    async def test_cleanup_still_releases_the_channel(
        self,
        pump_boundary,
        cancellable_queue,
        consume_generator,
        fast_liveness_poll,
        queue_exists,
        background_tasks,
    ):
        # THE thing that must not be skipped: on_cleanup_complete is how the
        # caller returns its pool checkout, so skipping it would trade a
        # zombie stream for a leaked channel.
        on_cleanup = AsyncMock()
        generator = consume_generator(cancellable_queue, on_cleanup_complete=on_cleanup)
        pump_boundary.put_nowait(MockAckableMessage(b'{"a": "b"}', delivery_tag=1))
        await anext(generator)
        cancellable_queue.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        await expect_terminal_error(generator, ConsumerCancelledError)
        await expect_cleanup(background_tasks)

        on_cleanup.assert_awaited_once()

    async def test_normal_close_still_cancels_the_consumer(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The control for the skips above: with the consumer still alive, an
        # ordinary client disconnect takes the unchanged path.
        await streaming.generator.aclose()
        await expect_cleanup(background_tasks)

        RabbitMQBase._cancel_queue_consumer.assert_awaited_once()

    async def test_a_stream_cancelled_mid_poll_is_not_consumer_loss(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # A quiet stream ends this way every time a client goes away: the task
        # driving the generator is cancelled while the loop sits inside the
        # idle poll. The consumer is alive, so cleanup owes the broker a real
        # basic.cancel -- treating the cancellation as consumer loss would
        # leak the consumer for the rest of the channel's life.
        await cancel_while_polling(streaming.generator)
        await expect_cleanup(background_tasks)

        RabbitMQBase._cancel_queue_consumer.assert_awaited_once()

    async def test_a_stream_cancelled_mid_poll_still_releases_the_channel(
        self,
        pump_boundary,
        cancellable_queue,
        consume_generator,
        fast_liveness_poll,
        queue_exists,
        background_tasks,
    ):
        on_cleanup = AsyncMock()
        generator = consume_generator(cancellable_queue, on_cleanup_complete=on_cleanup)
        pump_boundary.put_nowait(MockAckableMessage(b'{"a": "b"}', delivery_tag=1))
        await anext(generator)

        await cancel_while_polling(generator)
        await expect_cleanup(background_tasks)

        on_cleanup.assert_awaited_once()

    async def test_a_stream_cancelled_mid_poll_reports_only_the_cancellation(
        self, streaming, fast_liveness_poll, queue_exists
    ):
        # The caller must see its own CancelledError, not a
        # ConsumerCancelledError manufactured by a poll that happened to be
        # in flight.
        step = await cancel_while_polling(streaming.generator)

        assert step.cancelled()


@pytest.mark.asyncio
class TestConsumerLossRacedByShutdown:
    """
    A pod rollout that lands on an idle stream is a clean end, not an error.

    Both halves of the race are here. The connector can start closing while
    the loop is parked in the idle wait -- ``_next_message`` hands back its
    clean-shutdown sentinel and the loop must simply stop -- or it can start
    closing while the liveness check is mid-classification, in which case the
    consumer-loss error it produces describes the shutdown rather than a
    zombie and must not reach the client. Either way this is the most common
    moment a stream ends in production, and surfacing an INTERNAL for it would
    turn every rollout into a wave of client-visible errors.
    """

    @pytest_asyncio.fixture
    async def streaming(self, pump_boundary, cancellable_queue, consume_generator):
        """A live stream that has already delivered, with its first message held."""
        message = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)
        generator = consume_generator(cancellable_queue)
        pump_boundary.put_nowait(message)
        record = await anext(generator)

        yield SimpleNamespace(generator=generator, message=message, record=record)

    @pytest.fixture(params=["broker cancel", "queue deleted"])
    def lost_while_shutting_down(self, request, streaming, mocker):
        """
        The liveness check raises just as the connector goes into shutdown.

        Patched at ``_next_message`` because the flip has to land INSIDE the
        call: were the connector already closing, the loop's top-of-loop check
        would return before the check ever ran, and the handler under test
        would never be reached. Both consumer-loss types are covered, since
        the handler catches them as one tuple.
        """
        if request.param == "broker cancel":
            error = ConsumerCancelledError(LIVENESS_QUEUE_NAME, channel_closed=False)
        else:
            error = QueueNotFoundError(queue_name=LIVENESS_QUEUE_NAME)

        async def raise_as_shutdown_begins(*_args):
            RabbitMQBase.connector.closing = True
            raise error

        return mocker.patch.object(
            RabbitMQBase,
            "_next_message",
            new_callable=AsyncMock,
            side_effect=raise_as_shutdown_begins,
        )

    async def test_an_idle_stream_ends_without_an_error(
        self, streaming, fast_liveness_poll, queue_exists
    ):
        records = await drain_while_shutting_down(
            streaming.generator, RabbitMQBase.connector
        )

        assert records == []

    async def test_an_idle_shutdown_still_cancels_the_consumer(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # Nothing was lost here -- the consumer is alive and the broker is
        # still there -- so this takes the ordinary cleanup path in full.
        await drain_while_shutting_down(streaming.generator, RabbitMQBase.connector)
        await expect_cleanup(background_tasks)

        RabbitMQBase._cancel_queue_consumer.assert_awaited_once()

    async def test_an_idle_shutdown_still_requeues_the_outstanding_delivery(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The held delivery has to go back on the queue for the next pod to
        # serve; dropping it on shutdown would strand it until the ack timeout.
        await drain_while_shutting_down(streaming.generator, RabbitMQBase.connector)
        await expect_cleanup(background_tasks)

        streaming.message.reject.assert_awaited_once_with(requeue=True)

    async def test_a_consumer_loss_raced_by_shutdown_is_not_surfaced(
        self, streaming, lost_while_shutting_down
    ):
        # A consumer going away as the pools drain is expected, so the loop
        # swallows it rather than ending the client's stream with an INTERNAL.
        records = [record async for record in streaming.generator]

        assert records == []

    async def test_a_consumer_loss_raced_by_shutdown_still_cancels_the_consumer(
        self, streaming, lost_while_shutting_down, background_tasks
    ):
        # The swallowed error must not also be recorded as consumer loss: this
        # is an ordinary shutdown, so cleanup owes the broker its basic.cancel.
        [record async for record in streaming.generator]
        await expect_cleanup(background_tasks)

        RabbitMQBase._cancel_queue_consumer.assert_awaited_once()

    async def test_a_consumer_loss_raced_by_shutdown_still_requeues(
        self, streaming, lost_while_shutting_down, background_tasks
    ):
        [record async for record in streaming.generator]
        await expect_cleanup(background_tasks)

        streaming.message.reject.assert_awaited_once_with(requeue=True)
