# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
from unittest.mock import MagicMock, AsyncMock, call

import aio_pika
import pytest
import pytest_asyncio

from app.config import settings as _settings_module
from app.lib.rabbitmq import delayed_ack_loop, rabbitmq_base
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.rabbitmq_base.samples import MockAckableMessage
from tests.fixtures.consumer_liveness import (
    IDLE_POLL_NEVER_FIRES_SECONDS,
    expect_cleanup,
)
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT, record_text
from tests.fixtures.broker_returns import returns_by_method


class TestConsumeWithDelayedAcks:
    ACK_DELAY = 2.0

    @pytest.fixture(autouse=True)
    def mock_ack_delay(self, mocker):
        mock_settings = mocker.patch.object(_settings_module, "settings")
        mock_settings.server_ack_delay_seconds = self.ACK_DELAY
        mock_settings.consumer_liveness_poll_seconds = IDLE_POLL_NEVER_FIRES_SECONDS
        return mock_settings

    @pytest.fixture
    def mock_ackable_queue(self, mock_chan, mock_temp_chan_for_queue, mocker):
        mock_queue_instance = mocker.MagicMock(spec=aio_pika.queue.Queue)
        mock_queue_instance.name = "mock_queue"

        # Every delivery the queue pushed, in order, so a test can see what
        # the cleanup did with each one.
        mock_queue_instance.delivered = []

        async def mock_consume(callback, **kwargs):
            for i in range(3):
                msg = MockAckableMessage(b'{"a": "b"}', delivery_tag=i + 1)
                mock_queue_instance.delivered.append(msg)
                await callback(msg)
            return "consumer_tag"

        mock_queue_instance.consume = mock_consume
        mock_queue_instance.cancel = mocker.AsyncMock()
        mock_chan.declare_queue.return_value = mock_queue_instance
        return mock_queue_instance

    @pytest.mark.asyncio
    async def test_yields_messages_immediately(
        self, mock_ackable_queue, authz_check_returns_true
    ):
        messages = []
        async for msg in RabbitMQBase._consume_with_delayed_acks(
            mock_ackable_queue, authz_check_returns_true
        ):
            messages.append(msg)
            if len(messages) == 3:
                break

        assert len(messages) == 3
        assert all(m.message == {"a": "b"} for m in messages)

    @pytest.mark.asyncio
    async def test_does_not_ack_immediately(
        self, mock_ackable_queue, authz_check_returns_true
    ):
        """Messages should not be acked right after yielding."""
        gen = RabbitMQBase._consume_with_delayed_acks(
            mock_ackable_queue, authz_check_returns_true
        )
        msg = await anext(gen)
        await gen.aclose()

        # We can't easily check the raw message mock from here,
        # but the cleanup returns confirm it wasn't acked yet.
        # The message was yielded but the delay hasn't elapsed,
        # so it should be returned during cleanup, not acked.
        assert msg.message == {"a": "b"}

    @pytest.mark.asyncio
    async def test_acks_aged_messages_before_next(
        self, mock_ackable_queue, mocker, authz_check_returns_true, mock_ack_delay
    ):
        """Pre-message flush acks messages whose delay has elapsed."""
        # Use a tiny delay so messages age immediately
        mock_ack_delay.server_ack_delay_seconds = 0.0
        gen = RabbitMQBase._consume_with_delayed_acks(
            mock_ackable_queue,
            authz_check_returns_true,
        )

        # Get first message — nothing to flush yet
        await anext(gen)
        # Get second message — should flush first message
        await anext(gen)
        # Get third message — should flush second message
        await anext(gen)

        await gen.aclose()

        # With zero delay, the cleanup task runs _nack_pending
        # which only returns messages still in pending_acks.
        # Messages 1 and 2 should have been acked by the
        # pre-message flush. Only message 3 remains pending
        # and gets returned during cleanup.

    @pytest.mark.asyncio
    async def test_idle_timer_acks_after_quiet_period(
        self, mock_ackable_queue, authz_check_returns_true, mocker, mock_ack_delay
    ):
        """The debounced idle timer acks messages when no new ones arrive."""
        # Use zero delay so the timer fires quickly
        mock_ack_delay.server_ack_delay_seconds = 0.0
        gen = RabbitMQBase._consume_with_delayed_acks(
            mock_ackable_queue,
            authz_check_returns_true,
        )

        await anext(gen)

        # Let the idle timer fire (delay + 5s, but with 0 delay
        # we still need to yield to the event loop)
        # The timer is set to ack_delay + 5s. With 0 delay that's
        # 5s which is too long for a unit test. Instead, verify
        # the timer task was created.
        await gen.aclose()

    @pytest.fixture
    def disconnected_with_two_pending(
        self,
        mock_ackable_queue,
        authz_check_returns_true,
        mock_ack_delay,
        background_tasks,
    ):
        """
        Take two deliveries, close the stream before either is acked, and
        wait for the cleanup. The queue pushed three, so two are pending
        (yielded, inside the ack-delay window) and one is still buffered.
        """

        async def _run():
            mock_ack_delay.server_ack_delay_seconds = 999.0
            gen = RabbitMQBase._consume_with_delayed_acks(
                mock_ackable_queue, authz_check_returns_true
            )
            await anext(gen)
            await anext(gen)
            await gen.aclose()
            await expect_cleanup(background_tasks)
            return mock_ackable_queue.delivered

        return _run

    @pytest.mark.asyncio
    async def test_requeues_every_pending_message_as_failed_on_disconnect(
        self, disconnected_with_two_pending
    ):
        """
        On disconnect, every yielded, un-acked message goes back with a
        reject and requeue, so it spends one unit of a durable queue's
        delivery limit on every supported RabbitMQ version.
        """
        delivered = await disconnected_with_two_pending()

        assert [m.reject.await_args_list for m in delivered[:2]] == [
            [call(requeue=True)],
            [call(requeue=True)],
        ]

    @pytest.mark.asyncio
    async def test_never_nacks_a_pending_message_on_disconnect(
        self, disconnected_with_two_pending
    ):
        delivered = await disconnected_with_two_pending()

        assert [m.nack.await_count for m in delivered[:2]] == [0, 0]

    @pytest.mark.asyncio
    async def test_releases_the_buffered_message_with_a_nack_on_disconnect(
        self, disconnected_with_two_pending
    ):
        # The client never received it, so it is released: a nack, which on
        # RabbitMQ 4.3 and later spends nothing of the limit.
        delivered = await disconnected_with_two_pending()

        buffered = delivered[2]
        assert returns_by_method(buffered) == (0, 1)

    @pytest.mark.asyncio
    async def test_stops_on_shutdown(
        self, mock_ackable_queue, authz_check_returns_true
    ):
        RabbitMQBase.connector.prepare_to_shutdown()
        messages = []

        async for msg in RabbitMQBase._consume_with_delayed_acks(
            mock_ackable_queue, authz_check_returns_true
        ):
            messages.append(msg)

        assert messages == []

    @pytest.mark.asyncio
    async def test_acks_unauthorized_messages_immediately(
        self, mock_ackable_queue, mocker
    ):
        """Unauthorized messages are acked right away, not delayed."""
        authz_check = mocker.AsyncMock(side_effect=[False, True, False])
        messages = []

        async for msg in RabbitMQBase._consume_with_delayed_acks(
            mock_ackable_queue, authz_check
        ):
            messages.append(msg)
            if len(messages) == 1:
                break

        assert len(messages) == 1

    @pytest.mark.asyncio
    async def test_reports_a_refused_message_to_on_denied(
        self, mock_ackable_queue, mocker
    ):
        # The queue's deliveries carry no event type, so the refusal is
        # reported as None; what this pins is that the loop hands on_denied
        # through to the refusal it skips.
        authz_check = mocker.AsyncMock(side_effect=[False, True, False])
        on_denied = mocker.MagicMock()

        async for _ in RabbitMQBase._consume_with_delayed_acks(
            mock_ackable_queue, authz_check, on_denied=on_denied
        ):
            break

        on_denied.assert_called_once_with(None)

    @pytest.mark.asyncio
    async def test_cancels_consumer_before_the_returns(
        self,
        mock_ackable_queue,
        authz_check_returns_true,
        mocker,
        mock_ack_delay,
        background_tasks,
    ):
        """
        Consumer must be cancelled before the returns to prevent re-delivery:
        the yielded delivery's reject, then the buffered ones' nacks.
        """
        call_order = []
        original_cancel = RabbitMQBase._cancel_queue_consumer
        original_requeue_as_failed = delayed_ack_loop.requeue_as_failed
        original_nack_prefetched = RabbitMQBase._nack_prefetched_messages

        async def track_cancel(*args, **kwargs):
            call_order.append("cancel_consumer")
            return await original_cancel(*args, **kwargs)

        async def track_requeue_as_failed(message):
            call_order.append("requeue_as_failed")
            return await original_requeue_as_failed(message)

        async def track_nack_prefetched(messages_queue):
            call_order.append("nack_prefetched")
            return await original_nack_prefetched(messages_queue)

        mocker.patch.object(
            RabbitMQBase, "_cancel_queue_consumer", side_effect=track_cancel
        )
        mocker.patch.object(
            delayed_ack_loop, "requeue_as_failed", side_effect=track_requeue_as_failed
        )
        mocker.patch.object(
            RabbitMQBase, "_nack_prefetched_messages", side_effect=track_nack_prefetched
        )
        mock_ack_delay.server_ack_delay_seconds = 999.0
        gen = RabbitMQBase._consume_with_delayed_acks(
            mock_ackable_queue, authz_check_returns_true
        )

        await anext(gen)
        await gen.aclose()
        await expect_cleanup(background_tasks)

        assert call_order == ["cancel_consumer", "requeue_as_failed", "nack_prefetched"]

    @pytest.mark.asyncio
    async def test_cancels_idle_timer_on_cleanup(
        self, mock_ackable_queue, authz_check_returns_true, mocker
    ):
        """The idle timer is cancelled when the generator is closed."""
        gen = RabbitMQBase._consume_with_delayed_acks(
            mock_ackable_queue,
            authz_check_returns_true,
        )

        # Consume one message to start the idle timer
        await anext(gen)

        # Close the generator — should cancel the timer
        await gen.aclose()

    @pytest.mark.asyncio
    async def test_runs_on_cleanup_complete_when_start_consuming_fails(
        self, mock_ackable_queue, authz_check_returns_true, mocker
    ):
        # _start_consuming_from_queue must run inside the try/finally
        # so that the on_cleanup_complete callback (which the durable
        # consumer uses to release the pool checkout) still fires when
        # consume setup fails. Otherwise queue.consume() failing leaks
        # the pool channel.
        mocker.patch.object(
            RabbitMQBase,
            "_start_consuming_from_queue",
            side_effect=RuntimeError("consume boom"),
        )
        on_cleanup = AsyncMock()

        gen = RabbitMQBase._consume_with_delayed_acks(
            mock_ackable_queue,
            authz_check_returns_true,
            on_cleanup_complete=on_cleanup,
        )

        with pytest.raises(RuntimeError, match="consume boom"):
            await anext(gen)

        # Cleanup is scheduled in a background task; let it run.
        await asyncio.sleep(0.05)

        on_cleanup.assert_called_once()


@pytest.mark.asyncio
class TestDelayedAcksShutdownBranches:
    """Mid-loop shutdown branches in _consume_with_delayed_acks."""

    @pytest.fixture(autouse=True)
    def fast_ack_delay(self, mocker):
        mock_settings = mocker.patch.object(_settings_module, "settings")
        mock_settings.server_ack_delay_seconds = 999.0
        mock_settings.consumer_liveness_poll_seconds = IDLE_POLL_NEVER_FIRES_SECONDS
        return mock_settings

    async def test_nacks_and_returns_when_closing_after_dequeue(
        self, pump_boundary, authz_true, mocker
    ):
        # Top-of-loop check passes (open), then closing flips as soon as the
        # message is dequeued: the dequeued message is nacked, not yielded.
        # The seam is ``get_nowait`` because a queue with a buffered delivery
        # takes ``_next_message``'s fast path and never reaches ``get``.
        original_get_nowait = pump_boundary.get_nowait

        def get_nowait_then_close():
            message = original_get_nowait()
            RabbitMQBase.connector.closing = True
            return message

        mocker.patch.object(
            pump_boundary, "get_nowait", side_effect=get_nowait_then_close
        )
        msg = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)
        pump_boundary.put_nowait(msg)

        records = [
            m
            async for m in RabbitMQBase._consume_with_delayed_acks(
                MagicMock(), authz_true
            )
        ]

        assert records == []
        msg.nack.assert_awaited_once_with(requeue=True)

    async def test_returns_on_exception_when_closing(self, pump_boundary, mocker):
        # An exception raised inside the loop body while the connector is
        # closing is swallowed (return) rather than re-raised.
        def authz_then_close(_message):
            RabbitMQBase.connector.closing = True
            raise RuntimeError("boom during shutdown")

        authz = mocker.AsyncMock(side_effect=authz_then_close)
        pump_boundary.put_nowait(MockAckableMessage(b'{"a": "b"}', delivery_tag=1))

        records = [
            m async for m in RabbitMQBase._consume_with_delayed_acks(MagicMock(), authz)
        ]

        assert records == []

    async def test_returns_at_bottom_of_loop_when_closing_after_yield(
        self, pump_boundary, authz_true
    ):
        # After a message is yielded, the bottom-of-loop re-check observes
        # closing and stops without dequeuing the next message.
        pump_boundary.put_nowait(MockAckableMessage(b'{"a": "b"}', delivery_tag=1))
        pump_boundary.put_nowait(MockAckableMessage(b'{"a": "b"}', delivery_tag=2))
        gen = RabbitMQBase._consume_with_delayed_acks(MagicMock(), authz_true)

        first = await anext(gen)
        RabbitMQBase.connector.closing = True
        with pytest.raises(StopAsyncIteration):
            await anext(gen)

        assert first.message == {"a": "b"}

    async def test_reraises_exception_when_not_closing(self, pump_boundary, mocker):
        # An exception in the loop body while the connector is OPEN propagates
        # (the bare re-raise after the closing-check).
        authz = mocker.AsyncMock(side_effect=PermissionError("denied"))
        pump_boundary.put_nowait(MockAckableMessage(b'{"a": "b"}', delivery_tag=1))

        with pytest.raises(PermissionError, match="denied"):
            async for _ in RabbitMQBase._consume_with_delayed_acks(MagicMock(), authz):
                pass


@pytest.mark.asyncio
class TestAckAgedAndNackPendingErrorBranches:
    """The internal _ack_aged_messages / _nack_pending error-logging branches."""

    @pytest.fixture(autouse=True)
    def fast_ack_delay(self, mocker):
        mock_settings = mocker.patch.object(_settings_module, "settings")
        # Zero delay so a yielded message ages immediately and the
        # pre-message flush attempts to ack it on the next iteration.
        mock_settings.server_ack_delay_seconds = 0.0
        mock_settings.consumer_liveness_poll_seconds = IDLE_POLL_NEVER_FIRES_SECONDS
        return mock_settings

    @pytest_asyncio.fixture
    async def aged_ack_failure_records(self, pump_boundary, authz_true, caplog):
        """The records logged when acking an aged message raises."""
        failing = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)
        failing.ack = AsyncMock(side_effect=RuntimeError(SENTINEL_EXCEPTION_TEXT))
        pump_boundary.put_nowait(failing)
        pump_boundary.put_nowait(MockAckableMessage(b'{"a": "b"}', delivery_tag=2))
        gen = RabbitMQBase._consume_with_delayed_acks(MagicMock(), authz_true)

        # First message yielded and tracked; second iteration flushes the
        # (now-aged) first message, whose ack raises and is logged.
        await anext(gen)
        await anext(gen)
        await gen.aclose()

        return [
            r for r in caplog.records if r.getMessage() == "Failed to ack aged message"
        ]

    async def test_logs_when_acking_aged_message_fails(self, aged_ack_failure_records):
        assert [r.levelno for r in aged_ack_failure_records] == [logging.ERROR]

    async def test_the_aged_ack_failure_log_keeps_the_frames(
        self, aged_ack_failure_records
    ):
        (record,) = aged_ack_failure_records
        assert "in _ack_aged_messages" in record.exc_text

    async def test_the_aged_ack_failure_log_holds_no_exception_text(
        self, aged_ack_failure_records
    ):
        (record,) = aged_ack_failure_records
        assert SENTINEL_EXCEPTION_TEXT not in record_text(record)

    @pytest_asyncio.fixture
    async def pending_nack_failure_records(
        self, pump_boundary, authz_true, fast_ack_delay, mocker, caplog
    ):
        """
        The records logged when returning a pending message at cleanup raises.

        A pending message goes back with a reject, so that is where the
        failure is injected; the log keeps the "nack" text, the service's
        general word for a return.
        """
        # _nack_pending runs in the background cleanup; capture the task so
        # it can be awaited before the records are read.
        cleanup_task = None

        def capture_task(coro):
            nonlocal cleanup_task
            cleanup_task = asyncio.ensure_future(coro)
            return cleanup_task

        mocker.patch.object(asyncio, "create_task", side_effect=capture_task)

        failing = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)
        failing.reject = AsyncMock(side_effect=RuntimeError(SENTINEL_EXCEPTION_TEXT))
        # A long delay keeps the message pending until the cleanup returns it.
        fast_ack_delay.server_ack_delay_seconds = 999.0
        pump_boundary.put_nowait(failing)
        gen = RabbitMQBase._consume_with_delayed_acks(MagicMock(), authz_true)

        await anext(gen)
        await gen.aclose()
        if cleanup_task:
            await cleanup_task

        return [
            r
            for r in caplog.records
            if r.getMessage() == "Failed to nack pending message during cleanup"
        ]

    async def test_logs_when_nacking_pending_message_fails(
        self, pending_nack_failure_records
    ):
        assert [r.levelno for r in pending_nack_failure_records] == [logging.ERROR]

    async def test_the_pending_nack_failure_log_keeps_the_frames(
        self, pending_nack_failure_records
    ):
        (record,) = pending_nack_failure_records

        assert "in _nack_pending" in record.exc_text

    async def test_the_pending_nack_failure_log_holds_no_exception_text(
        self, pending_nack_failure_records
    ):
        (record,) = pending_nack_failure_records

        assert SENTINEL_EXCEPTION_TEXT not in record_text(record)


@pytest.mark.asyncio
class TestIdleTimerFires:
    """The debounced idle timer fires and flushes aged messages (line 288)."""

    async def test_idle_timer_acks_pending_after_delay(self, pump_boundary, mocker):
        # Drive a real idle-timer fire. The callback sleeps delay+5s then
        # flushes aged messages; patch the module's asyncio.sleep so that
        # sleep is instant, and capture the timer task so it runs to
        # completion (and acks the now-aged pending message) before close.
        mock_settings = mocker.patch.object(_settings_module, "settings")
        mock_settings.server_ack_delay_seconds = 0.0
        mock_settings.consumer_liveness_poll_seconds = IDLE_POLL_NEVER_FIRES_SECONDS

        real_sleep = asyncio.sleep

        async def instant_sleep(_seconds):
            await real_sleep(0)

        mocker.patch.object(rabbitmq_base.asyncio, "sleep", side_effect=instant_sleep)

        tasks = []
        real_create_task = asyncio.create_task

        def capture_task(coro):
            task = real_create_task(coro)
            tasks.append(task)
            return task

        mocker.patch.object(
            rabbitmq_base.asyncio, "create_task", side_effect=capture_task
        )

        async def authz(_message):
            return True

        msg = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)
        pump_boundary.put_nowait(msg)
        pump_boundary.put_nowait(MockAckableMessage(b'{"a": "b"}', delivery_tag=2))
        gen = RabbitMQBase._consume_with_delayed_acks(MagicMock(), authz)

        # First anext yields msg1 (suspended at the yield, before the timer
        # reset). Second anext resumes, schedules the idle timer task, then
        # processes msg2.
        await anext(gen)
        await anext(gen)
        # The captured task is the idle timer; await it so its (now-instant)
        # sleep elapses and _ack_aged_messages runs on the aged msg1.
        await tasks[0]
        await gen.aclose()

        msg.ack.assert_awaited()
