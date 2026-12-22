# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from types import SimpleNamespace

import aio_pika
import pytest
import pytest_asyncio
from notification_common.errors.errors import QueueNotFoundError

from app.lib.queue_names import redact_queue_name
from app.lib.rabbitmq import rabbitmq_base
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.consumer_liveness import LIVENESS_QUEUE_NAME, PUMP_CONSUMER_TAG
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT, record_text
from tests.fixtures.reconnect_token import NON_DURABLE_QUEUE_NAME, RECONNECT_TOKEN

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


@pytest.mark.asyncio
class TestRaiseIfConsumerLost:
    """
    The predicate that turns a silently-dead AMQP consumer into a terminal
    stream error (issue b.9gj).
    """

    async def test_returns_when_the_tag_is_registered_on_an_open_channel(
        self, live_queue, queue_exists
    ):
        assert (
            await RabbitMQBase._raise_if_consumer_lost(live_queue, PUMP_CONSUMER_TAG)
            is None
        )

    async def test_does_not_touch_the_broker_when_the_consumer_is_alive(
        self, live_queue, queue_exists
    ):
        # The check runs on every idle poll of every open stream, so the
        # healthy path must stay purely in-process.
        await RabbitMQBase._raise_if_consumer_lost(live_queue, PUMP_CONSUMER_TAG)

        queue_exists.assert_not_awaited()

    async def test_raises_consumer_cancelled_when_the_tag_is_gone(
        self, make_consumer_queue, queue_exists
    ):
        # A broker-initiated Basic.Cancel (e.g. the queue being deleted from
        # under us) leaves the channel OPEN and merely drops the tag.
        queue = make_consumer_queue(consumer_tags=())

        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

    async def test_raises_consumer_cancelled_when_the_channel_is_closed(
        self, make_consumer_queue, queue_exists
    ):
        # The ack-timeout kill from the 2026-08-24 incident: the broker
        # closes the whole channel with precondition_failed.
        queue = make_consumer_queue(is_closed=True, consumer_tags=())

        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

    async def test_does_not_read_the_registry_of_a_closed_channel(
        self, make_consumer_queue, queue_exists
    ):
        # A closed channel is conclusive on its own; asking it for an underlay
        # would raise rather than answer.
        queue = make_consumer_queue(is_closed=True)

        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

        assert queue.channel.underlay_call_count == 0

    async def test_raises_consumer_cancelled_when_the_channel_has_no_underlay(
        self, make_consumer_queue, queue_exists
    ):
        # Mid-reopen: aio-pika reports the channel as not-closed but has no
        # underlay yet, so it is certainly not carrying our consumer.
        queue = make_consumer_queue(
            underlay_error=aio_pika.exceptions.ChannelInvalidStateError(
                "Channel was not opened"
            )
        )

        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

    async def test_raises_queue_not_found_when_the_queue_was_deleted(
        self, make_consumer_queue, queue_deleted
    ):
        # A deleted queue is a DIFFERENT client remedy from a cancelled
        # consumer: reprovision, not reconnect. The classification is what
        # earns the extra broker round trip.
        queue = make_consumer_queue(consumer_tags=())

        with pytest.raises(QueueNotFoundError):
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

    async def test_classifies_against_the_queues_broker_name(
        self, make_consumer_queue, queue_deleted
    ):
        queue = make_consumer_queue(consumer_tags=())

        with pytest.raises(QueueNotFoundError):
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

        # The queue is asserted VERBATIM and by nothing else: the broker
        # knows no other spelling. The exportable rendering is derived
        # inside `_assert_queue_exists` from this same name, so there is
        # nothing to pass alongside it.
        queue_deleted.assert_awaited_once_with(LIVENESS_QUEUE_NAME)

    async def test_reports_an_open_channel_when_only_the_tag_was_dropped(
        self, make_consumer_queue, queue_exists
    ):
        # This flag is what decides whether cleanup still nacks the
        # outstanding deliveries, and a per-consumer cancel on a live channel
        # requeues nothing -- so they are still ours to hand back.
        queue = make_consumer_queue(consumer_tags=())

        with pytest.raises(ConsumerCancelledError) as raised:
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

        assert raised.value.channel_closed is False

    async def test_reports_a_closed_channel_when_the_channel_was_killed(
        self, make_consumer_queue, queue_exists
    ):
        # The broker requeued every unacked delivery when it closed the
        # channel, which is what lets cleanup skip the nacks.
        queue = make_consumer_queue(is_closed=True, consumer_tags=())

        with pytest.raises(ConsumerCancelledError) as raised:
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

        assert raised.value.channel_closed is True

    async def test_reports_a_closed_channel_when_there_is_no_underlay(
        self, make_consumer_queue, queue_exists
    ):
        # A channel mid-reopen has already lost the incarnation our delivery
        # tags belonged to, which is a channel close by any other name.
        queue = make_consumer_queue(
            underlay_error=aio_pika.exceptions.ChannelInvalidStateError(
                "Channel was not opened"
            )
        )

        with pytest.raises(ConsumerCancelledError) as raised:
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

        assert raised.value.channel_closed is True

    async def test_reports_a_cancel_when_the_classification_cannot_answer(
        self, make_consumer_queue, queue_check_unreachable
    ):
        # The consumer is already known lost; only the CAUSE is unknown. If
        # the broker error escaped instead, the client would get a bare,
        # unactionable 500 -- and because that type is not a consumer-loss
        # one, cleanup would go down the full cancel-and-nack path against a
        # broker that just failed to answer.
        queue = make_consumer_queue(consumer_tags=())

        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

    async def test_keeps_the_unanswered_classification_as_the_cause(
        self, make_consumer_queue, queue_check_unreachable
    ):
        # The real broker error must stay on the chain: it is the only record
        # of why the classification could not be made.
        queue = make_consumer_queue(consumer_tags=())

        with pytest.raises(ConsumerCancelledError) as raised:
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

        assert isinstance(
            raised.value.__cause__, aio_pika.exceptions.AMQPConnectionError
        )

    async def test_carries_the_channel_state_when_the_classification_fails(
        self, make_consumer_queue, queue_check_unreachable
    ):
        # The detection-time fact still decides cleanup on this path, so a
        # failed classification must not lose it.
        queue = make_consumer_queue(is_closed=True, consumer_tags=())

        with pytest.raises(ConsumerCancelledError) as raised:
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

        assert raised.value.channel_closed is True


@pytest.mark.asyncio
class TestRaiseIfConsumerLostUnansweredClassificationLog:
    """
    A classification the broker cannot answer is logged at WARNING with the
    traceback's frames and the error's class, never its text.
    """

    @pytest_asyncio.fixture
    async def unanswered_record(
        self, broker_connection_up, make_consumer_queue, mocker, caplog
    ):
        mocker.patch.object(
            RabbitMQBase,
            "_assert_queue_exists",
            new_callable=mocker.AsyncMock,
            side_effect=aio_pika.exceptions.AMQPConnectionError(
                SENTINEL_EXCEPTION_TEXT
            ),
        )
        queue = make_consumer_queue(consumer_tags=())

        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

        # The runbook names this line's logger, so the record must carry it.
        (record,) = [
            r
            for r in caplog.records
            if r.name == rabbitmq_base.logger.name
            and "could not reach the broker" in r.getMessage()
        ]
        return record

    async def test_is_logged_at_warning(self, unanswered_record):
        assert unanswered_record.levelno == logging.WARNING

    async def test_keeps_the_frames(self, unanswered_record):
        assert "in _raise_if_consumer_lost" in unanswered_record.exc_text

    async def test_names_the_error_class(self, unanswered_record):
        assert unanswered_record.exc_text.endswith("AMQPConnectionError")

    async def test_holds_no_error_text(self, unanswered_record):
        assert SENTINEL_EXCEPTION_TEXT not in record_text(unanswered_record)


@pytest.mark.asyncio
class TestRaiseIfConsumerLostWhileTheConnectionIsDown:
    """
    The short circuit that spares a broker which is already struggling.

    The classifying round trip opens a temporary channel and retries it three
    times a second apart. Against a connection that is itself down it can only
    fail -- and that connection is shared by every stream on the pod, so this
    is precisely the case where classification would storm the broker while it
    is least able to answer.
    """

    async def test_ends_the_stream_with_a_reconnect_signal(
        self, make_consumer_queue, broker_connection_down
    ):
        queue = make_consumer_queue(consumer_tags=())

        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

    async def test_does_not_classify_against_a_broker_it_cannot_reach(
        self, make_consumer_queue, queue_exists, broker_connection_down
    ):
        queue = make_consumer_queue(consumer_tags=())

        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

        queue_exists.assert_not_awaited()

    async def test_reports_the_deliveries_as_already_requeued(
        self, make_consumer_queue, broker_connection_down
    ):
        # The broker requeues every unacked delivery on a connection it has
        # lost, so cleanup must skip the nacks regardless of what this channel
        # handle -- which still reports itself open -- would suggest.
        queue = make_consumer_queue(consumer_tags=())

        with pytest.raises(ConsumerCancelledError) as raised:
            await RabbitMQBase._raise_if_consumer_lost(queue, PUMP_CONSUMER_TAG)

        assert raised.value.channel_closed is True


@pytest.mark.asyncio
class TestRaiseIfConsumerLostAcrossAChannelReopen:
    """
    The incarnation comparison that stops a reopened channel reading healthy.

    The flagship ack-timeout kill of issue b.9gj is a channel CLOSE, and
    closing a channel requeues every unacked delivery on it. Measured against a
    live broker, aio-pika reopens that channel in place ~75 ms later while the
    liveness poll runs on a ~1 s cadence -- so reading the wrapper's
    ``is_closed`` classified the death as a live-channel cancel, and cleanup
    then nacked delivery tags the broker had already taken back, logging one
    caught ``ChannelInvalidStateError`` per outstanding delivery. Comparing
    incarnations instead makes ``channel_closed`` mean only what it says.
    """

    @pytest.fixture
    def reopened(self, make_consumer_queue):
        """
        A channel that died under its consumer and was reopened in place.

        ``kill`` then ``reopen`` on the SAME wrapper is what aio-pika does: the
        wrapper object is reused, ``is_closed`` goes back to False, and only
        the underlay is new. Production declares queues with ``robust=False``,
        so the fresh registry comes back without our tag.
        """
        queue = make_consumer_queue()
        started_on = RabbitMQBase._channel_incarnation(queue)
        queue.channel.kill()
        queue.channel.reopen()
        return SimpleNamespace(queue=queue, started_on=started_on)

    async def test_a_healthy_consumer_on_its_own_incarnation_is_not_lost(
        self, live_queue, queue_exists
    ):
        # Non-vacuity for the whole class: if carrying an incarnation made the
        # healthy path report loss, every quiet stream would die on its first
        # idle poll.
        assert (
            await RabbitMQBase._raise_if_consumer_lost(
                live_queue,
                PUMP_CONSUMER_TAG,
                RabbitMQBase._channel_incarnation(live_queue),
            )
            is None
        )

    async def test_a_tag_dropped_from_the_same_incarnation_leaves_the_channel_open(
        self, make_consumer_queue, queue_exists
    ):
        # The one case that still means "the deliveries are ours to nack": a
        # per-consumer basic.cancel against the very channel the consumer was
        # started on requeues nothing, so skipping the nacks here would send
        # the channel back to the pool with its prefetch budget burned.
        queue = make_consumer_queue()
        started_on = RabbitMQBase._channel_incarnation(queue)
        queue.channel.cancel_consumer(PUMP_CONSUMER_TAG)

        with pytest.raises(ConsumerCancelledError) as raised:
            await RabbitMQBase._raise_if_consumer_lost(
                queue, PUMP_CONSUMER_TAG, started_on
            )

        assert raised.value.channel_closed is False

    async def test_the_reopened_wrapper_reads_open(self, reopened):
        # The premise of every case below, asserted rather than assumed: this
        # is the reading that used to be believed, and if the fake stopped
        # reproducing it the rest of the class would pass vacuously.
        assert reopened.queue.channel.is_closed is False

    async def test_a_reopened_channel_ends_the_stream(self, reopened, queue_exists):
        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._raise_if_consumer_lost(
                reopened.queue, PUMP_CONSUMER_TAG, reopened.started_on
            )

    async def test_a_reopened_channel_is_reported_as_a_channel_death(
        self, reopened, queue_exists
    ):
        # THE fix. The wrapper reads open, but the incarnation our delivery
        # tags belonged to is gone and the broker requeued them when it closed
        # it, so cleanup must skip its now-futile nacks.
        with pytest.raises(ConsumerCancelledError) as raised:
            await RabbitMQBase._raise_if_consumer_lost(
                reopened.queue, PUMP_CONSUMER_TAG, reopened.started_on
            )

        assert raised.value.channel_closed is True

    async def test_the_incarnation_outranks_the_registry(
        self, make_consumer_queue, queue_exists
    ):
        # A tag present on a DIFFERENT incarnation is not our consumer: the
        # deliveries died with the channel it was started on however the new
        # registry looks. The registry alone would call this healthy and leave
        # the stream hanging on a consumer nothing feeds.
        queue = make_consumer_queue()
        started_on = RabbitMQBase._channel_incarnation(queue)
        queue.channel.kill()
        queue.channel.reopen(consumer_tags=(PUMP_CONSUMER_TAG,))

        with pytest.raises(ConsumerCancelledError) as raised:
            await RabbitMQBase._raise_if_consumer_lost(
                queue, PUMP_CONSUMER_TAG, started_on
            )

        assert raised.value.channel_closed is True

    async def test_without_a_captured_incarnation_a_reopen_reads_as_a_live_cancel(
        self, reopened, queue_exists
    ):
        # The degraded path, pinned so its cost is visible rather than
        # discovered. With no incarnation to compare, the check falls back to
        # the wrapper's own state and cannot see the death -- the loss is still
        # detected off the empty registry, but classified as a live-channel
        # cancel. Every production caller captures one; this is what a caller
        # that could not looks like.
        with pytest.raises(ConsumerCancelledError) as raised:
            await RabbitMQBase._raise_if_consumer_lost(
                reopened.queue, PUMP_CONSUMER_TAG
            )

        assert raised.value.channel_closed is False


class TestConsumerCancelledError:
    """The terminal error a broker-cancelled consumer ends the stream with."""

    def test_tells_the_client_to_reconnect(self):
        error = ConsumerCancelledError(LIVENESS_QUEUE_NAME, channel_closed=False)

        assert "Reconnect" in error.user_message

    def test_keeps_the_broker_queue_name_out_of_the_client_message(self):
        # ``event-queue:<id>`` is an internal identifier; the client
        # never supplied it in that spelling and can do nothing with it.
        error = ConsumerCancelledError(LIVENESS_QUEUE_NAME, channel_closed=False)

        assert LIVENESS_QUEUE_NAME not in error.user_message

    def test_logs_the_broker_queue_name_for_operators(self):
        # It still has to reach the logs, or an operator cannot tie the
        # terminated stream to a queue.
        error = ConsumerCancelledError(LIVENESS_QUEUE_NAME, channel_closed=False)

        assert LIVENESS_QUEUE_NAME in str(error)

    def test_is_not_the_capacity_shed_status(self):
        # 503 is the capacity-shed code the Envoy retry policy and the
        # capacity metrics key on. A dead consumer is not a capacity
        # condition, so it must not borrow that signal.
        error = ConsumerCancelledError(LIVENESS_QUEUE_NAME, channel_closed=False)

        assert error.status_code == 500


class TestConsumerCancelledErrorRedactsANonDurableName:
    """
    "Log-only" is exactly why a non-durable name is redacted first.

    This message is re-logged on every stream the broker cancels, and a
    non-durable broker name embeds the stream's reconnect token -- the
    queue's identifier, kept out of telemetry as defense in depth. The
    durable spelling is left verbatim (above) because an operator needs it
    to find the queue in the broker.
    """

    @pytest.fixture
    def error(self):
        return ConsumerCancelledError(NON_DURABLE_QUEUE_NAME, channel_closed=False)

    def test_does_not_log_the_reconnect_token(self, error):
        assert RECONNECT_TOKEN not in str(error)

    def test_logs_the_redacted_broker_name(self, error):
        assert f"queue_name: {redact_queue_name(NON_DURABLE_QUEUE_NAME)}" in str(error)

    def test_keeps_the_reconnect_token_out_of_the_client_message(self, error):
        assert RECONNECT_TOKEN not in error.user_message
