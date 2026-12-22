# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock

import aio_pika
import pytest
import pytest_asyncio

from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.rabbitmq_base.samples import MockAckableMessage
from tests.fixtures.broker_returns import returns_by_method, returns_of
from tests.fixtures.consumer_liveness import expect_cleanup


class TestConsumeWithClientAcks:
    @pytest.fixture
    def ack_tracker(self):
        return AckTracker()

    @pytest.fixture
    def mock_ackable_queue(self, mock_chan, mock_temp_chan_for_queue, mocker):
        mock_queue_instance = mocker.MagicMock(spec=aio_pika.queue.Queue)
        mock_queue_instance.name = "mock_queue"

        # Every delivery the queue pushed, in order, so a test can see what
        # the cleanup did with each one.
        mock_queue_instance.delivered = []

        # noinspection PyUnusedLocal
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
    async def test_yields_messages_with_delivery_tags(
        self, mock_ackable_queue, authz_check_returns_true, ack_tracker
    ):
        messages = []
        async for msg in RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue, authz_check_returns_true, ack_tracker
        ):
            messages.append(msg)
            if len(messages) == 3:
                break

        assert len(messages) == 3
        assert [m.delivery_tag for m in messages] == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_tracks_messages_in_ack_tracker(
        self, mock_ackable_queue, authz_check_returns_true, ack_tracker
    ):
        gen = RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue, authz_check_returns_true, ack_tracker
        )
        await anext(gen)

        assert ack_tracker.in_flight_count == 1

        await gen.aclose()

    @pytest.mark.asyncio
    async def test_acks_unauthorized_messages_silently(
        self, mock_ackable_queue, mocker, ack_tracker
    ):
        authz_check = mocker.AsyncMock(side_effect=[False, True, False])
        messages = []

        async for msg in RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue, authz_check, ack_tracker
        ):
            messages.append(msg)
            if len(messages) == 1:
                break

        # Only 1 message should be yielded (the authorized one)
        assert len(messages) == 1

    @pytest.mark.asyncio
    async def test_reports_a_refused_message_to_on_denied(
        self, mock_ackable_queue, mocker, ack_tracker
    ):
        # The queue's deliveries carry no event type, so the refusal is
        # reported as None; what this pins is that the loop hands on_denied
        # through to the refusal it skips.
        authz_check = mocker.AsyncMock(side_effect=[False, True, False])
        on_denied = mocker.MagicMock()

        async for _ in RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue, authz_check, ack_tracker, on_denied=on_denied
        ):
            break

        on_denied.assert_called_once_with(None)

    @pytest.mark.asyncio
    async def test_empties_the_tracker_in_finally_on_disconnect(
        self, mock_ackable_queue, authz_check_returns_true, ack_tracker, mocker
    ):
        cleanup_task = None

        def capture_task(coro):
            nonlocal cleanup_task
            cleanup_task = asyncio.ensure_future(coro)
            return cleanup_task

        mocker.patch("asyncio.create_task", side_effect=capture_task)

        gen = RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue, authz_check_returns_true, ack_tracker
        )
        # Consume one message
        await anext(gen)
        assert ack_tracker.in_flight_count == 1

        # Simulate disconnect by closing the generator
        await gen.aclose()
        await cleanup_task

        # AckTracker should have returned the in-flight message
        assert ack_tracker.in_flight_count == 0

    @pytest.fixture
    def closed_after_one_delivery(
        self,
        mock_ackable_queue,
        authz_check_returns_true,
        ack_tracker,
        background_tasks,
    ):
        """
        Take one delivery, close the stream and wait for its cleanup. The
        queue pushed three, so one is held by the client and two are still
        buffered when the cleanup runs.
        """

        async def _run():
            gen = RabbitMQBase._consume_with_client_acks(
                mock_ackable_queue, authz_check_returns_true, ack_tracker
            )
            await anext(gen)
            await gen.aclose()
            await expect_cleanup(background_tasks)
            return mock_ackable_queue.delivered

        return _run

    @pytest.mark.asyncio
    async def test_cleanup_requeues_the_held_delivery_as_failed(
        self, closed_after_one_delivery
    ):
        # A reject with requeue: the client held it, so its return spends
        # one unit of the delivery limit on every supported RabbitMQ version.
        delivered = await closed_after_one_delivery()

        held = delivered[0]
        held.reject.assert_awaited_once_with(requeue=True)

    @pytest.mark.asyncio
    async def test_cleanup_never_nacks_the_held_delivery(
        self, closed_after_one_delivery
    ):
        delivered = await closed_after_one_delivery()

        held = delivered[0]
        held.nack.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cleanup_releases_the_buffered_deliveries_with_a_nack(
        self, closed_after_one_delivery
    ):
        # The client never received these, so they are released: a nack,
        # which on RabbitMQ 4.3 and later spends nothing of the limit.
        delivered = await closed_after_one_delivery()

        buffered = delivered[1:]
        assert [returns_by_method(m) for m in buffered] == [(0, 1), (0, 1)]

    @pytest.mark.asyncio
    async def test_nacks_prefetched_messages_on_cleanup(
        self, mock_ackable_queue, authz_check_returns_true, ack_tracker, mocker
    ):
        spy_nack_prefetched = mocker.spy(RabbitMQBase, "_nack_prefetched_messages")

        cleanup_task = None

        def capture_task(coro):
            nonlocal cleanup_task
            cleanup_task = asyncio.ensure_future(coro)
            return cleanup_task

        mocker.patch("asyncio.create_task", side_effect=capture_task)

        gen = RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue, authz_check_returns_true, ack_tracker
        )
        await anext(gen)
        await gen.aclose()
        await cleanup_task

        spy_nack_prefetched.assert_called_once()

    @pytest.mark.asyncio
    async def test_schedules_cleanup_as_background_task(
        self, mock_ackable_queue, authz_check_returns_true, ack_tracker, mocker
    ):
        # Only the cleanup is swallowed. The consumer start is a task too, and
        # the loop waits on it, so it runs for real.
        scheduled = []
        real_create_task = asyncio.create_task

        def capture_cleanup(coro, **kwargs):
            scheduled.append(coro.__name__)
            if coro.__name__ != "_cleanup":
                return real_create_task(coro, **kwargs)
            coro.close()
            return mocker.MagicMock()

        mocker.patch.object(asyncio, "create_task", side_effect=capture_cleanup)

        gen = RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue, authz_check_returns_true, ack_tracker
        )
        await anext(gen)
        await gen.aclose()

        assert scheduled.count("_cleanup") == 1

    @pytest.mark.asyncio
    async def test_cancels_consumer_before_the_returns(
        self, mock_ackable_queue, authz_check_returns_true, ack_tracker, mocker
    ):
        """Consumer must be cancelled before the returns to prevent re-delivery."""
        call_order = []

        original_cancel = RabbitMQBase._cancel_queue_consumer
        original_requeue_all_failed = ack_tracker.requeue_all_failed

        async def track_cancel(*args, **kwargs):
            call_order.append("cancel_consumer")
            return await original_cancel(*args, **kwargs)

        async def track_requeue_all_failed():
            call_order.append("requeue_all_failed")
            return await original_requeue_all_failed()

        mocker.patch.object(
            RabbitMQBase, "_cancel_queue_consumer", side_effect=track_cancel
        )
        mocker.patch.object(
            ack_tracker, "requeue_all_failed", side_effect=track_requeue_all_failed
        )

        cleanup_task = None

        def capture_task(coro):
            nonlocal cleanup_task
            cleanup_task = asyncio.ensure_future(coro)
            return cleanup_task

        mocker.patch("asyncio.create_task", side_effect=capture_task)

        gen = RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue, authz_check_returns_true, ack_tracker
        )
        await anext(gen)
        await gen.aclose()
        await cleanup_task

        assert call_order == ["cancel_consumer", "requeue_all_failed"]

    @pytest.mark.asyncio
    async def test_stops_on_shutdown(
        self, mock_ackable_queue, authz_check_returns_true, ack_tracker
    ):
        RabbitMQBase.connector.prepare_to_shutdown()
        messages = []

        async for msg in RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue, authz_check_returns_true, ack_tracker
        ):
            messages.append(msg)

        assert messages == []

    @pytest.mark.asyncio
    async def test_nacks_and_returns_on_mid_message_shutdown(
        self, mock_ackable_queue, mocker, ack_tracker
    ):
        call_count = 0

        async def authz_check_with_shutdown(_msg):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                RabbitMQBase.connector.prepare_to_shutdown()
            return True

        messages = []
        async for msg in RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue, authz_check_with_shutdown, ack_tracker
        ):
            messages.append(msg)

        # Gets 2 messages: shutdown is set during 2nd authz but it still
        # returns True, so message 2 is yielded before the closing check
        assert len(messages) == 2

    @pytest.mark.asyncio
    async def test_an_authorization_exception_ends_the_stream_as_itself(
        self, mock_ackable_queue, mocker, ack_tracker
    ):
        # The nack, cancel and drain that precede the raise are pinned on
        # _parse_and_authorize itself, in TestParseAndAuthorize.
        authz_check = mocker.AsyncMock(side_effect=PermissionError("denied"))

        with pytest.raises(PermissionError, match="denied"):
            async for _ in RabbitMQBase._consume_with_client_acks(
                mock_ackable_queue, authz_check, ack_tracker
            ):
                pass

    @pytest.mark.asyncio
    async def test_runs_on_cleanup_complete_when_start_consuming_fails(
        self, mock_ackable_queue, authz_check_returns_true, ack_tracker, mocker
    ):
        # Symmetric guarantee with the delayed-acks variant: if
        # _start_consuming_from_queue raises, on_cleanup_complete
        # still fires so the caller's pool-channel release runs.
        mocker.patch.object(
            RabbitMQBase,
            "_start_consuming_from_queue",
            side_effect=RuntimeError("consume boom"),
        )
        on_cleanup = AsyncMock()

        gen = RabbitMQBase._consume_with_client_acks(
            mock_ackable_queue,
            authz_check_returns_true,
            ack_tracker,
            on_cleanup_complete=on_cleanup,
        )

        with pytest.raises(RuntimeError, match="consume boom"):
            await anext(gen)

        await asyncio.sleep(0.05)

        on_cleanup.assert_called_once()


@pytest.mark.asyncio
class TestClientAcksShutdownBranches:
    """Mid-loop shutdown branches in _consume_with_client_acks."""

    async def test_nacks_and_returns_when_closing_after_dequeue(
        self, pump_boundary, authz_true, mocker
    ):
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
        tracker = AckTracker()

        records = [
            m
            async for m in RabbitMQBase._consume_with_client_acks(
                MagicMock(), authz_true, tracker
            )
        ]

        assert records == []
        msg.nack.assert_awaited_once_with(requeue=True)

    async def test_returns_on_exception_when_closing(self, pump_boundary, mocker):
        def authz_then_close(_message):
            RabbitMQBase.connector.closing = True
            raise RuntimeError("boom during shutdown")

        authz = mocker.AsyncMock(side_effect=authz_then_close)
        pump_boundary.put_nowait(MockAckableMessage(b'{"a": "b"}', delivery_tag=1))
        tracker = AckTracker()

        records = [
            m
            async for m in RabbitMQBase._consume_with_client_acks(
                MagicMock(), authz, tracker
            )
        ]

        assert records == []


@pytest.mark.asyncio
class TestClientAckLoopCleanupOnAMarkedTracker:
    """
    A tracker marked dead narrows this loop's cleanup, even though the loop
    itself never saw an error (issues b.qsa, b.xr7).

    This is the flagship ack-timeout shape: the client settles a tag at the
    moment the broker kills the channel, so the settle fails FIRST -- on the
    settle side of the servicer's merge, ahead of the loop's next idle
    liveness poll. The tracker marks itself at that failing settle, and the
    merge then tears this generator down with ``consumer_lost_exc`` still
    None. Reading the verdict off the tracker is the only way the cleanup
    learns the channel is gone.

    These arms mark the tracker and then close the generator with
    ``aclose()``, which pins how the cleanup reads the verdict, not the
    order production reaches it in. The production order -- a settle
    failing while this loop is waiting on its next delivery -- is pinned end
    to end by ``TestASettleSideChannelDeathNarrowsTheEventSideCleanup`` in
    ``tests/app/grpc/event_consumer_servicer/test_pending_read_cleanup.py``.
    """

    @pytest_asyncio.fixture
    async def streaming(self, pump_boundary, cancellable_queue, authz_true):
        """
        A live client-ack stream that has already delivered, with its first
        message held and the session tracker exposed.

        The delivery matters: every assertion here is about what happens to
        an OUTSTANDING delivery, and would be vacuous with none in flight.
        The loop is built directly rather than through ``consume_generator``
        (in ``test_consumer_loss.py``) because that fixture owns its tracker
        privately, and the tracker is the seam under test.
        """
        tracker = AckTracker()
        message = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)
        generator = RabbitMQBase._consume_with_client_acks(
            cancellable_queue, authz_true, tracker
        )
        pump_boundary.put_nowait(message)
        record = await anext(generator)

        yield SimpleNamespace(
            generator=generator,
            tracker=tracker,
            message=message,
            record=record,
        )

    async def test_cleanup_skips_the_consumer_cancel(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        streaming.tracker.mark_channel_dead()

        await streaming.generator.aclose()
        await expect_cleanup(background_tasks)

        RabbitMQBase._cancel_queue_consumer.assert_not_awaited()

    async def test_cleanup_skips_the_outstanding_return(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # Both methods are counted: the healthy cleanup returns this delivery
        # with a reject, so a nack count alone would pass vacuously.
        streaming.tracker.mark_channel_dead()

        await streaming.generator.aclose()
        await expect_cleanup(background_tasks)

        assert returns_of(streaming.message) == 0

    async def test_cleanup_skips_the_prefetched_nacks(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The buffered deliveries the broker pushed but the client never saw
        # died with the incarnation exactly as the in-flight ones did, so the
        # skip has to cover both halves of the cleanup, not just the tracker.
        streaming.tracker.mark_channel_dead()

        await streaming.generator.aclose()
        await expect_cleanup(background_tasks)

        RabbitMQBase._nack_prefetched_messages.assert_not_awaited()

    async def test_cleanup_still_releases_the_channel(
        self,
        pump_boundary,
        cancellable_queue,
        authz_true,
        fast_liveness_poll,
        queue_exists,
        background_tasks,
    ):
        # THE thing that must not be skipped: on_cleanup_complete is how the
        # caller returns its pool checkout, so a narrowing that also skipped
        # it would trade a doomed nack for a leaked channel.
        tracker = AckTracker()
        on_cleanup = AsyncMock()
        generator = RabbitMQBase._consume_with_client_acks(
            cancellable_queue, authz_true, tracker, on_cleanup_complete=on_cleanup
        )
        pump_boundary.put_nowait(MockAckableMessage(b'{"a": "b"}', delivery_tag=1))
        await anext(generator)
        tracker.mark_channel_dead()

        await generator.aclose()
        await expect_cleanup(background_tasks)

        on_cleanup.assert_awaited_once()

    async def test_an_unmarked_tracker_still_cancels_the_consumer(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The control arm. Same teardown, same fixtures, tracker left alone:
        # an ordinary client disconnect on a healthy channel takes the full
        # cleanup path. Without this the skips above would pass for a cleanup
        # that had simply stopped doing anything.
        await streaming.generator.aclose()
        await expect_cleanup(background_tasks)

        RabbitMQBase._cancel_queue_consumer.assert_awaited_once()

    async def test_an_unmarked_tracker_still_requeues_the_outstanding_delivery(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        await streaming.generator.aclose()
        await expect_cleanup(background_tasks)

        streaming.message.reject.assert_awaited_once_with(requeue=True)

    async def test_a_mark_landing_after_the_generator_closed_still_counts(
        self, streaming, fast_liveness_poll, queue_exists, background_tasks
    ):
        # The verdict is read INSIDE the cleanup task, not captured when the
        # task is scheduled. The generator's finally reaches
        # ``create_task(_cleanup())`` and returns before the task body ever
        # runs, so a mark landing in that window must still narrow the
        # cleanup. A settle that fails at the same moment the stream is torn
        # down for another reason marks the tracker in exactly that window.
        await streaming.generator.aclose()
        streaming.tracker.mark_channel_dead()

        await expect_cleanup(background_tasks)

        assert returns_of(streaming.message) == 0
