# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.config import settings as _settings_module
from app.lib.rabbitmq import rabbitmq_base
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.rabbitmq_base.samples import (
    AUTHORIZED_BODY,
    MockAckableMessage,
    error_ending_the_stream,
)
from tests.fixtures.consumer_liveness import (
    CONSUMER_LOSS_TIMEOUT_S,
    close_connector_on_dequeue,
    drain,
    expect_cleanup,
)
from tests.fixtures.dead_channel import dead_channel_failures, unrelated_failures
from tests.fixtures.broker_returns import returns_of

# ---------------------------------------------------------------------------
# A dead channel found by one of the consume loop's OWN settles (issue b.7yv)
#
# The loops settle some deliveries themselves. This module covers the
# delayed-ack loop's flush of aged deliveries, in the loop and from its idle
# timer, and the nack of a delivery dequeued as the pod shuts down. The
# per-delivery skip-acks and nack are covered in
# ``test_own_operation_on_a_dead_channel.py``. Each goes to the consumer's
# own channel, so a dead-channel error from one of them is direct evidence
# that the consumer's incarnation is gone -- the same verdict the idle
# liveness poll reaches.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def aged_ack_failure(
    pump_boundary,
    cancellable_queue,
    authz_true,
    quiet_liveness_poll,
    background_tasks,
    mocker,
):
    """
    Run a delayed-ack stream until its in-loop flush acks an aged delivery
    whose ack raises.

    Two deliveries are yielded while nothing ages, so both are pending.
    The delay then drops to zero, and the next step's flush pops the first
    and acks it. The second is still pending when that ack fails -- the
    outstanding delivery a healthy cleanup would hand back -- and a fourth
    delivery stays buffered behind the third, which triggered the flush.

    :returns: A callable taking the injected failure and returning what the
        stream did with it, once the cleanup task has finished.
    """

    async def _run(failure):
        aged = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=1)
        aged.ack.side_effect = failure
        outstanding = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=2)
        trigger = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=3)
        buffered = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=4)
        for message in (aged, outstanding, trigger, buffered):
            pump_boundary.put_nowait(message)
        on_cleanup = AsyncMock()
        mocker.patch.object(
            _settings_module.settings, "server_ack_delay_seconds", 999.0
        )
        generator = RabbitMQBase._consume_with_delayed_acks(
            cancellable_queue, authz_true, on_cleanup_complete=on_cleanup
        )

        await anext(generator)
        await anext(generator)
        mocker.patch.object(_settings_module.settings, "server_ack_delay_seconds", 0.0)
        error = await error_ending_the_stream(generator)
        await expect_cleanup(background_tasks)

        return SimpleNamespace(
            error=error,
            failure=failure,
            outstanding=outstanding,
            on_cleanup=on_cleanup,
        )

    return _run


@pytest.mark.asyncio
class TestDelayedAckFlushOnADeadChannel:
    """
    The delayed-ack loop's in-loop flush of aged deliveries is one of its
    own broker operations too.

    A failed ack there is logged and skipped unless it is a dead-channel
    error. That one says the channel is gone rather than that one ack
    failed -- every remaining ack would fail the same way and log an ERROR
    each -- so it ends the stream as consumer loss, exactly like the
    per-delivery operations.
    """

    @dead_channel_failures
    async def test_the_stream_ends_with_a_reconnect_signal(
        self, aged_ack_failure, make_failure
    ):
        stream = await aged_ack_failure(make_failure())

        assert isinstance(stream.error, ConsumerCancelledError)

    @dead_channel_failures
    async def test_the_error_records_the_channel_as_closed(
        self, aged_ack_failure, make_failure
    ):
        stream = await aged_ack_failure(make_failure())

        assert getattr(stream.error, "channel_closed", None) is True

    @dead_channel_failures
    async def test_the_error_is_chained_to_the_dead_channel_error(
        self, aged_ack_failure, make_failure
    ):
        stream = await aged_ack_failure(make_failure())

        assert stream.error.__cause__ is stream.failure

    @dead_channel_failures
    async def test_cleanup_skips_the_consumer_cancel(
        self, aged_ack_failure, make_failure
    ):
        await aged_ack_failure(make_failure())

        RabbitMQBase._cancel_queue_consumer.assert_not_awaited()

    @dead_channel_failures
    async def test_the_flush_stops_at_the_dead_channel_ack(
        self, aged_ack_failure, make_failure
    ):
        # Every remaining ack would fail the same way, so the next aged
        # delivery is left pending rather than acked into a dead channel.
        stream = await aged_ack_failure(make_failure())

        stream.outstanding.ack.assert_not_awaited()

    @dead_channel_failures
    async def test_cleanup_skips_the_outstanding_return(
        self, aged_ack_failure, make_failure
    ):
        # The delivery the flush left pending is not handed back either, by
        # either method: the broker requeued it when it closed the channel.
        stream = await aged_ack_failure(make_failure())

        assert returns_of(stream.outstanding) == 0

    @dead_channel_failures
    async def test_cleanup_skips_the_prefetched_nacks(
        self, aged_ack_failure, make_failure
    ):
        await aged_ack_failure(make_failure())

        RabbitMQBase._nack_prefetched_messages.assert_not_awaited()

    @dead_channel_failures
    async def test_cleanup_still_releases_the_channel(
        self, aged_ack_failure, make_failure
    ):
        stream = await aged_ack_failure(make_failure())

        stream.on_cleanup.assert_awaited_once()

    @unrelated_failures
    async def test_another_ack_failure_does_not_end_the_stream(
        self, aged_ack_failure, make_failure
    ):
        # The control arm: one ack failing for a reason that says nothing
        # about the channel is still logged and skipped, and the delivery
        # that triggered the flush is yielded as usual.
        stream = await aged_ack_failure(make_failure())

        assert stream.error is None


@pytest.fixture
def shutdown_on_second_dequeue(pump_boundary, mocker):
    """The first delivery stays outstanding; the second meets a shutdown."""
    return close_connector_on_dequeue(pump_boundary, RabbitMQBase.connector, mocker)


@pytest_asyncio.fixture
async def shutdown_nack_failure(
    shutdown_on_second_dequeue,
    cancellable_queue,
    consume_loop,
    authz_true,
    quiet_liveness_poll,
    background_tasks,
):
    """
    Run a stream into a shutdown whose nack of the dequeued delivery raises.

    :returns: A callable taking the injected failure and returning what the
        stream did with it, once the cleanup task has finished.
    """

    async def _run(failure):
        outstanding = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=1)
        at_shutdown = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=2)
        at_shutdown.nack.side_effect = failure
        buffered = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=3)
        for message in (outstanding, at_shutdown, buffered):
            shutdown_on_second_dequeue.put_nowait(message)
        on_cleanup = AsyncMock()
        generator = consume_loop(
            cancellable_queue, authz_true, on_cleanup_complete=on_cleanup
        )

        await anext(generator)
        try:
            remaining = await asyncio.wait_for(
                drain(generator), timeout=CONSUMER_LOSS_TIMEOUT_S
            )
            error = None
        except Exception as exc:  # captured for the assertions
            remaining = None
            error = exc
        await expect_cleanup(background_tasks)

        return SimpleNamespace(
            remaining=remaining,
            error=error,
            outstanding=outstanding,
            on_cleanup=on_cleanup,
        )

    return _run


@pytest.mark.asyncio
class TestShutdownNackOnADeadChannel:
    """
    A shutdown nack that finds the channel dead ends the stream cleanly but
    still narrows the cleanup, in both durable loops.

    The connector is closing, so the client gets no error -- an ordinary pod
    shutdown must not surface as an INTERNAL. The dead-channel error is
    still proof the channel is gone, so the cancel and the returns are
    skipped as on every other consumer-loss path.
    """

    @dead_channel_failures
    async def test_the_stream_ends_without_an_error(
        self, shutdown_nack_failure, make_failure
    ):
        stream = await shutdown_nack_failure(make_failure())

        assert stream.error is None

    @dead_channel_failures
    async def test_nothing_more_is_yielded(self, shutdown_nack_failure, make_failure):
        stream = await shutdown_nack_failure(make_failure())

        assert stream.remaining == []

    @dead_channel_failures
    async def test_cleanup_skips_the_consumer_cancel(
        self, shutdown_nack_failure, make_failure
    ):
        await shutdown_nack_failure(make_failure())

        RabbitMQBase._cancel_queue_consumer.assert_not_awaited()

    @dead_channel_failures
    async def test_cleanup_skips_the_outstanding_return(
        self, shutdown_nack_failure, make_failure
    ):
        stream = await shutdown_nack_failure(make_failure())

        assert returns_of(stream.outstanding) == 0

    @dead_channel_failures
    async def test_cleanup_skips_the_prefetched_nacks(
        self, shutdown_nack_failure, make_failure
    ):
        await shutdown_nack_failure(make_failure())

        RabbitMQBase._nack_prefetched_messages.assert_not_awaited()

    @dead_channel_failures
    async def test_cleanup_still_releases_the_channel(
        self, shutdown_nack_failure, make_failure
    ):
        stream = await shutdown_nack_failure(make_failure())

        stream.on_cleanup.assert_awaited_once()

    @unrelated_failures
    async def test_another_shutdown_nack_failure_keeps_the_cleanup_whole(
        self, shutdown_nack_failure, make_failure
    ):
        # The control arm: the channel is alive, so the outstanding delivery
        # still has to go back on the queue for the next pod to serve, as a
        # reject, since the client held it.
        stream = await shutdown_nack_failure(make_failure())

        stream.outstanding.reject.assert_awaited_once_with(requeue=True)


@pytest_asyncio.fixture
async def idle_timer_flush(
    pump_boundary,
    cancellable_queue,
    authz_true,
    quiet_liveness_poll,
    background_tasks,
    mocker,
    caplog,
):
    """
    Fire the delayed-ack loop's idle timer over two aged pending deliveries.

    Both deliveries are yielded while nothing ages, so both are pending and
    the timer is scheduled. ``asyncio.sleep`` is made instant so the timer's
    quiet period elapses at once, and the delay drops to zero before the
    timer task first runs, so its flush finds both aged. The generator is
    left suspended at its yield, as a stream is between deliveries.

    :returns: A callable taking the failures for the first and second
        delivery's ack (None for one that succeeds) and returning the timer
        task, the deliveries, the generator and the records the flush
        logged at WARNING or above.
    """
    real_sleep = asyncio.sleep

    async def _instant_sleep(_seconds):
        await real_sleep(0)

    generators = []

    async def _run(first_failure, second_failure=None):
        first = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=1)
        first.ack.side_effect = first_failure
        second = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=2)
        second.ack.side_effect = second_failure
        pump_boundary.put_nowait(first)
        pump_boundary.put_nowait(second)
        mocker.patch.object(
            _settings_module.settings, "server_ack_delay_seconds", 999.0
        )
        mocker.patch.object(rabbitmq_base.asyncio, "sleep", side_effect=_instant_sleep)
        generator = RabbitMQBase._consume_with_delayed_acks(
            cancellable_queue, authz_true
        )
        generators.append(generator)

        await anext(generator)
        await anext(generator)
        # Nothing has suspended since the second step scheduled the timer,
        # so its task has not run yet and reads the delay set here.
        mocker.patch.object(_settings_module.settings, "server_ack_delay_seconds", 0.0)
        timer = next(
            task
            for task in background_tasks
            if task.get_coro().__name__ == "_idle_timer_callback"
        )
        with caplog.at_level(logging.WARNING, logger=rabbitmq_base.logger.name):
            done, _pending = await asyncio.wait(
                {timer}, timeout=CONSUMER_LOSS_TIMEOUT_S
            )
        if not done:
            pytest.fail(
                f"the idle timer did not finish within {CONSUMER_LOSS_TIMEOUT_S}s"
            )

        return SimpleNamespace(
            timer=timer,
            first=first,
            second=second,
            generator=generator,
            warning_records=[
                record
                for record in caplog.records
                if record.name == rabbitmq_base.logger.name
                and record.levelno >= logging.WARNING
            ],
        )

    yield _run

    for generator in generators:
        await generator.aclose()
    await expect_cleanup(background_tasks)


@pytest.mark.asyncio
class TestIdleTimerFlushOnADeadChannel:
    """
    A dead-channel error from the idle timer's flush ends the timer and
    nothing else.

    The timer is a background task: it cannot end the stream and does not
    record the loss. It stops at the first dead-channel ack, because every
    remaining ack would fail the same way, and it logs nothing at WARNING or
    above -- the loop's next own broker operation or its idle liveness poll finds
    the same dead channel and ends the stream.
    """

    @dead_channel_failures
    async def test_the_timer_completes_without_an_exception(
        self, idle_timer_flush, make_failure
    ):
        flush = await idle_timer_flush(make_failure())

        assert flush.timer.exception() is None

    @dead_channel_failures
    async def test_the_next_aged_ack_is_not_attempted(
        self, idle_timer_flush, make_failure
    ):
        flush = await idle_timer_flush(make_failure())

        flush.second.ack.assert_not_awaited()

    @dead_channel_failures
    async def test_nothing_is_logged_at_warning_or_above(
        self, idle_timer_flush, make_failure
    ):
        # The timer's own line is DEBUG: the stream that owns the channel
        # reports the loss, so an incident is not logged once per idle timer.
        flush = await idle_timer_flush(make_failure())

        assert flush.warning_records == []

    @dead_channel_failures
    async def test_the_stream_is_not_ended_by_it(
        self, idle_timer_flush, pump_boundary, make_failure
    ):
        flush = await idle_timer_flush(make_failure())
        pump_boundary.put_nowait(MockAckableMessage(AUTHORIZED_BODY, delivery_tag=3))

        record = await asyncio.wait_for(
            anext(flush.generator), timeout=CONSUMER_LOSS_TIMEOUT_S
        )

        assert record.message == {"a": "b"}

    @unrelated_failures
    async def test_another_failure_is_logged_once_per_message(
        self, idle_timer_flush, make_failure
    ):
        # The control arm: an ack failing for a reason that says nothing
        # about the channel is logged and the flush moves on, so two such
        # failures are two ERROR lines.
        flush = await idle_timer_flush(make_failure(), second_failure=make_failure())

        assert [
            (record.levelname, record.getMessage()) for record in flush.warning_records
        ] == [
            ("ERROR", "Failed to ack aged message"),
            ("ERROR", "Failed to ack aged message"),
        ]

    @unrelated_failures
    async def test_another_failure_still_attempts_the_next_aged_ack(
        self, idle_timer_flush, make_failure
    ):
        flush = await idle_timer_flush(make_failure())

        flush.second.ack.assert_awaited_once()
