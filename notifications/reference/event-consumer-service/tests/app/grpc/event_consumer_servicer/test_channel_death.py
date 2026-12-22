# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
A dead channel ends the two settle streams as a classified cancelled consumer.

Pins the shared dead-channel wrapper directly, then ConsumeDurableEventsWithAcks
and ManageDeadLetteredEvents end to end: the classified error, and the tracker
mark that narrows the cleanup. The non-durable stream's channel death is pinned
in ``test_filter_update_stream``.
"""

import aio_pika
import pytest
from unittest.mock import AsyncMock, MagicMock

from app.config import settings
from app.grpc.event_consumer_servicer import (
    EventConsumerServicer,
)
from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeDurableEventsWithAcksRequest,
    ManageDeadLetteredEventsRequest,
)
from tests.app.grpc.event_consumer_servicer.rpcs import (
    ACTION,
    DEAD_CHANNEL_QUEUE_ID,
    OUTCOME,
    idle_event_generator,
)
from tests.fixtures.dead_channel import UNRELATED_FAILURES, dead_channel_failures

#: The aio-pika message method each request field settles through: a client
#: nack goes to the broker as a reject with requeue.
_MESSAGE_METHOD = {"ack": "ack", "nack": "reject"}


def _settle_failure_rig(mocker, failure, verb="nack"):
    """
    Patch ``DurableQueueConsumer.consume_with_acks`` so settling delivery
    tag 1 fails with ``failure``.

    ``verb`` names the request field the client settles with. The REAL
    ``AckTracker`` is used, holding one aio-pika message whose matching
    method (``ack`` for an ack, ``reject`` for a nack) raises: that is
    where a dead channel actually surfaces, and it keeps the tracker's own
    pop-then-settle ordering in the path under test. Passing
    ``failure=None`` gives the healthy control arm, where the settle
    succeeds and the stream ends normally.
    """
    tracker = AckTracker()
    message = AsyncMock(spec=aio_pika.abc.AbstractIncomingMessage)
    message.delivery_tag = 1
    if failure is not None:
        getattr(message, _MESSAGE_METHOD[verb]).side_effect = failure
    tracker.track(message)

    async def _consume_with_acks(_queue_id):
        return idle_event_generator(), tracker

    mocker.patch.object(
        DurableQueueConsumer, "consume_with_acks", side_effect=_consume_with_acks
    )
    return tracker


class _RecordingGenerator:
    """
    A consume generator that yields nothing and records being closed.

    A plain async generator cannot carry a spy -- generator objects take no
    attribute assignment, so ``aclose`` cannot be wrapped -- and one that
    never started never sees GeneratorExit either. This stands in for the
    consume generator where the assertion is about the servicer's
    ``finally``, not about the loop's own behaviour.
    """

    def __init__(self):
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration

    async def aclose(self):
        self.closed = True


async def _settle_requests(verb, tag=1):
    """A client stream that opens the queue then settles one tag."""
    yield ConsumeDurableEventsWithAcksRequest(queue_id=DEAD_CHANNEL_QUEUE_ID)
    if verb == "nack":
        yield ConsumeDurableEventsWithAcksRequest(nack_delivery_tags=[tag])
    else:
        yield ConsumeDurableEventsWithAcksRequest(ack_delivery_tags=[tag])


# The broker spelling of a durable queue: the `event-queue` prefix joined
# to the client's queue_id, with nothing derived from the caller in
# between. What the mapped error must carry, because that is the spelling
# the broker-side log lines around the incident use.
_BROKER_QUEUE_NAME_PATTERN = r"queue_name: event-queue:" + DEAD_CHANNEL_QUEUE_ID


class TestDeadChannelMapped:
    """
    The shared primitive the three bidi streams wrap their merge in,
    exercised directly.

    The RPC-level classes below, and
    ``TestConsumeNonDurableEventsChannelDeath`` in
    ``test_filter_update_stream``, pin it end to end on each surface; these
    pin the helper's own contract -- the client-facing raise, and only for
    the dead-channel classes -- so a change to it fails here, at the one
    place it is written, rather than only in whichever RPC happens to cover
    it. It is classification only: the cleanup's dead-channel verdict comes
    from the failing broker call itself (``AckTracker`` marks itself at a
    failing settle), never from this wrapper.
    """

    @pytest.mark.asyncio
    @dead_channel_failures
    async def test_a_dead_channel_becomes_consumer_cancelled(self, make_failure):
        with pytest.raises(ConsumerCancelledError, match="Reconnect to resume"):
            async with EventConsumerServicer._dead_channel_mapped("event-queue:q"):
                raise make_failure()

    @pytest.mark.asyncio
    @dead_channel_failures
    async def test_the_mapped_error_records_the_channel_as_closed(self, make_failure):
        with pytest.raises(ConsumerCancelledError) as exc_info:
            async with EventConsumerServicer._dead_channel_mapped("q"):
                raise make_failure()

        assert exc_info.value.channel_closed is True

    @pytest.mark.asyncio
    async def test_the_mapped_error_is_chained_to_the_dead_channel_error(self):
        failure = aio_pika.exceptions.ChannelInvalidStateError()

        with pytest.raises(ConsumerCancelledError) as exc_info:
            async with EventConsumerServicer._dead_channel_mapped("q"):
                raise failure

        assert exc_info.value.__cause__ is failure

    @pytest.mark.asyncio
    async def test_the_error_carries_the_queue_name_it_was_given(self):
        with pytest.raises(ConsumerCancelledError, match="queue_name: the-broker-name"):
            async with EventConsumerServicer._dead_channel_mapped("the-broker-name"):
                raise aio_pika.exceptions.ChannelInvalidStateError()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "make_failure",
        [lambda: ValueError("a genuine internal bug"), *UNRELATED_FAILURES.values()],
        ids=["value_error", *UNRELATED_FAILURES],
    )
    async def test_an_unrelated_exception_is_not_mapped(self, make_failure):
        # The builtin ConnectionError arm matters on its own: aiormq's
        # closed-connection family subclasses it, so a catch widened to the
        # base class would map every unrelated socket failure as a dead
        # channel.
        failure = make_failure()

        with pytest.raises(type(failure)) as exc_info:
            async with EventConsumerServicer._dead_channel_mapped("q"):
                raise failure

        assert exc_info.value is failure

    @pytest.mark.asyncio
    async def test_a_consumer_cancelled_error_passes_through_as_itself(self):
        # The consume loops already end a stream with ConsumerCancelledError
        # when one of their own broker operations finds the channel dead,
        # and the liveness poll does when it finds the consumer gone. That
        # error carries the loop's own verdict, so the wrapper must not
        # replace it.
        failure = ConsumerCancelledError("q", channel_closed=False)

        with pytest.raises(ConsumerCancelledError) as exc_info:
            async with EventConsumerServicer._dead_channel_mapped("q"):
                raise failure

        assert exc_info.value is failure


class TestConsumeDurableEventsWithAcksChannelDeath:
    """
    A settle that fails because the channel is dead ends the stream with
    the classified ``ConsumerCancelledError``, not a bare INTERNAL.

    The dead-channel classes (``DEAD_CHANNEL_EXC``) are the ONLY ones
    mapped: an unrelated exception is a genuine internal bug and must still
    surface as itself, otherwise every server-side defect on this RPC would
    be reported to clients as "reconnect and resume" and quietly retried
    forever.
    """

    @staticmethod
    async def _drive(servicer, context, verb):
        return [
            r
            async for r in servicer.ConsumeDurableEventsWithAcks(
                _settle_requests(verb), context
            )
        ]

    @pytest.mark.asyncio
    @dead_channel_failures
    async def test_nack_on_a_dead_channel_ends_the_stream_as_consumer_cancelled(
        self, servicer, mock_context, mocker, make_failure
    ):
        _settle_failure_rig(mocker, make_failure())

        with pytest.raises(ConsumerCancelledError, match="Reconnect to resume"):
            await self._drive(servicer, mock_context, "nack")

    @pytest.mark.asyncio
    async def test_nack_on_a_dead_channel_records_the_channel_as_closed(
        self, servicer, mock_context, mocker
    ):
        # channel_closed=True is a statement of fact about the incarnation
        # that carried this session's delivery tags: every mapped class means
        # it is gone. It is the client-facing half of the classification --
        # what suppresses the doomed cleanup returns is the tracker mark, not
        # this flag (that mechanism is pinned separately below).
        _settle_failure_rig(mocker, aio_pika.exceptions.ChannelInvalidStateError())

        with pytest.raises(ConsumerCancelledError) as exc_info:
            await self._drive(servicer, mock_context, "nack")

        assert exc_info.value.channel_closed is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("verb", ["ack", "nack"], ids=["ack", "nack"])
    async def test_a_dead_channel_settle_marks_the_session_tracker(
        self, servicer, mock_context, mocker, verb
    ):
        # The end state of the mark that narrows the consume loop's cleanup.
        # The raise above is client-facing only: it never reaches the consume
        # generator, whose cleanup reads the verdict off this tracker. The
        # servicer's mapping does not mark it; the tracker marks itself at
        # the failing settle, so this pins only that the tracker's own mark
        # lands on this RPC's path. That it lands before the cleanup reads it
        # is pinned by ``TestASettleSideChannelDeathNarrowsTheEventSideCleanup``
        # in ``test_pending_read_cleanup``, whose consume loop is still waiting
        # when the settle fails.
        tracker = _settle_failure_rig(
            mocker, aio_pika.exceptions.ChannelInvalidStateError(), verb=verb
        )

        with pytest.raises(ConsumerCancelledError):
            await self._drive(servicer, mock_context, verb)

        assert tracker.channel_dead is True

    @pytest.mark.asyncio
    async def test_an_unrelated_settle_failure_leaves_the_tracker_unmarked(
        self, servicer, mock_context, mocker
    ):
        # The other half of "only the dead-channel classes are mapped": a
        # genuine internal bug must not also suppress the cleanup returns,
        # because on that path the channel is still alive and those
        # deliveries are still ours to hand back.
        tracker = _settle_failure_rig(mocker, ValueError("a genuine internal bug"))

        with pytest.raises(ValueError):
            await self._drive(servicer, mock_context, "nack")

        assert tracker.channel_dead is False

    @pytest.mark.asyncio
    async def test_a_healthy_stream_leaves_the_tracker_unmarked(
        self, servicer, mock_context, mocker
    ):
        # The control for every mark assertion above: a settle that succeeds
        # leaves the verdict alone, so the mark tracks the failure rather
        # than merely happening on every stream teardown.
        tracker = _settle_failure_rig(mocker, None)

        await self._drive(servicer, mock_context, "nack")

        assert tracker.channel_dead is False

    @pytest.mark.asyncio
    async def test_ack_on_a_dead_channel_ends_the_stream_as_consumer_cancelled(
        self, servicer, mock_context, mocker
    ):
        # The catch sits above the whole merge, so both verbs are covered by
        # one mapping. Pinned for the ack side too: a future refactor that
        # narrowed the catch to the nack loop would pass every nack test
        # above while silently regressing the ack side.
        _settle_failure_rig(
            mocker,
            aio_pika.exceptions.ChannelClosed(406, "PRECONDITION_FAILED"),
            verb="ack",
        )

        with pytest.raises(ConsumerCancelledError, match="Reconnect to resume"):
            await self._drive(servicer, mock_context, "ack")

    @pytest.mark.asyncio
    async def test_unrelated_settle_failure_is_not_mapped(
        self, servicer, mock_context, mocker
    ):
        _settle_failure_rig(mocker, ValueError("a genuine internal bug"))

        with pytest.raises(ValueError, match="a genuine internal bug"):
            await self._drive(servicer, mock_context, "nack")

    @pytest.mark.asyncio
    async def test_the_error_names_the_broker_queue(
        self, servicer, mock_context, mocker
    ):
        # The name goes to the log-only ``internal_message`` so the incident
        # correlates with the broker-side log lines around it, which carry
        # the broker spelling. The client still gets the generic guidance.
        _settle_failure_rig(mocker, aio_pika.exceptions.ChannelInvalidStateError())

        with pytest.raises(ConsumerCancelledError, match=_BROKER_QUEUE_NAME_PATTERN):
            await self._drive(servicer, mock_context, "nack")

    @pytest.mark.asyncio
    async def test_a_queue_name_resolution_failure_still_closes_the_generator(
        self, servicer, mock_context, mocker
    ):
        # The broker name is resolved INSIDE the try whose finally closes the
        # consume generator. Hoisting that line above the try would look
        # harmless -- it only feeds an error message -- but would leak the
        # generator's pool channel on every failure to resolve.
        recording = _RecordingGenerator()

        async def _consume_with_acks(_queue_id):
            return recording, AckTracker()

        mocker.patch.object(
            DurableQueueConsumer, "consume_with_acks", side_effect=_consume_with_acks
        )
        mocker.patch.object(
            DurableQueueConsumer,
            "_queue_name",
            side_effect=ValueError("cannot resolve the queue name"),
        )

        with pytest.raises(ValueError, match="cannot resolve the queue name"):
            await self._drive(servicer, mock_context, "nack")

        assert recording.closed is True

    @pytest.mark.asyncio
    async def test_the_error_does_not_name_the_client_queue_id_alone(
        self, servicer, mock_context, mocker
    ):
        # The client's queue_id is not a broker queue name: nothing in the
        # broker's logs is spelled that way, so an error carrying it bare
        # would be uncorrelatable. Pinned separately because the pattern
        # above still matches a string that merely CONTAINS the queue_id.
        _settle_failure_rig(mocker, aio_pika.exceptions.ChannelInvalidStateError())

        with pytest.raises(ConsumerCancelledError) as exc_info:
            await self._drive(servicer, mock_context, "nack")

        assert f"queue_name: {DEAD_CHANNEL_QUEUE_ID}" not in str(exc_info.value)


_DLQ_DEAD_CHANNEL_TAG = 1


def _dlq_settle_failure_rig(mocker, failure, verb="ack"):
    """
    Patch ``DeadLetterConsumer.browse`` so settling the browsed DLQ copy
    fails with ``failure``.

    The REAL ``AckTracker`` holds one aio-pika message whose ``ack`` (the
    DISCARD verb) or ``nack`` (LEAVE) raises: that is where a dead channel
    actually surfaces, and the production ``discard`` / ``leave`` handlers
    run unchanged over it. Passing ``failure=None`` gives the healthy
    control arm.
    """
    tracker = AckTracker()
    message = AsyncMock(spec=aio_pika.abc.AbstractIncomingMessage)
    message.delivery_tag = _DLQ_DEAD_CHANNEL_TAG
    if failure is not None:
        getattr(message, verb).side_effect = failure
    tag = tracker.track(message)
    tracker.describe_dead_letter(tag, "event-queue:queue-1", replayable=True)

    async def _browse():
        return idle_event_generator(), tracker, MagicMock()

    mocker.patch.object(DeadLetterConsumer, "browse", side_effect=_browse)
    return tracker


async def _dlq_action_requests(action):
    """A client stream that sends one DLQ action for the browsed copy."""
    yield ManageDeadLetteredEventsRequest(
        actions=[
            ManageDeadLetteredEventsRequest.ActionEntry(
                delivery_tag=_DLQ_DEAD_CHANNEL_TAG, action=action
            )
        ]
    )


class TestManageDeadLetteredEventsChannelDeath:
    """
    The DLQ browse gets the SAME classification as the durable
    consume-with-acks stream, because it has the same shape: a settle loop
    merged with an event-producing generator, where a DISCARD / LEAVE that
    lands after the broker killed the channel fails ahead of the browse
    side's next idle liveness poll.

    The browse holds its OWN tracker (one per session, from
    ``DeadLetterConsumer.browse``), and that is the one the browse
    generator's cleanup reads -- so marking anything else would leave the
    cleanup nacking DLQ copies the broker already requeued.
    """

    @staticmethod
    async def _drive(servicer, context, action):
        return [
            r
            async for r in servicer.ManageDeadLetteredEvents(
                _dlq_action_requests(action), context
            )
        ]

    @pytest.mark.asyncio
    @dead_channel_failures
    async def test_discard_on_a_dead_channel_ends_the_stream_as_consumer_cancelled(
        self, servicer, mock_context, mocker, make_failure
    ):
        # DISCARD acks the DLQ copy, so it is the ack-side verb here.
        _dlq_settle_failure_rig(mocker, make_failure(), verb="ack")

        with pytest.raises(ConsumerCancelledError, match="Reconnect to resume"):
            await self._drive(servicer, mock_context, ACTION.ACTION_DISCARD)

    @pytest.mark.asyncio
    async def test_leave_on_a_dead_channel_ends_the_stream_as_consumer_cancelled(
        self, servicer, mock_context, mocker
    ):
        # LEAVE nack-requeues the DLQ copy, the other settle verb. Covered
        # separately because a catch narrowed to one handler would pass every
        # DISCARD case above while regressing this one. The failure is
        # injected on ``nack`` because a DLQ return is a release, never a
        # reject, so this arm also fails if LEAVE ever sent a reject.
        _dlq_settle_failure_rig(
            mocker, aio_pika.exceptions.ChannelInvalidStateError(), verb="nack"
        )

        with pytest.raises(ConsumerCancelledError, match="Reconnect to resume"):
            await self._drive(servicer, mock_context, ACTION.ACTION_LEAVE)

    @pytest.mark.asyncio
    async def test_a_dead_channel_action_records_the_channel_as_closed(
        self, servicer, mock_context, mocker
    ):
        _dlq_settle_failure_rig(mocker, aio_pika.exceptions.ChannelClosed(406, "gone"))

        with pytest.raises(ConsumerCancelledError) as exc_info:
            await self._drive(servicer, mock_context, ACTION.ACTION_DISCARD)

        assert exc_info.value.channel_closed is True

    @pytest.mark.asyncio
    async def test_a_dead_channel_action_marks_the_browse_tracker(
        self, servicer, mock_context, mocker
    ):
        tracker = _dlq_settle_failure_rig(
            mocker, aio_pika.exceptions.ChannelInvalidStateError()
        )

        with pytest.raises(ConsumerCancelledError):
            await self._drive(servicer, mock_context, ACTION.ACTION_DISCARD)

        assert tracker.channel_dead is True

    @pytest.mark.asyncio
    async def test_the_error_names_the_dead_letter_queue(
        self, servicer, mock_context, mocker
    ):
        # The browse session's queue is the configured DLQ, not any durable
        # queue, so that is the name an operator triaging the incident needs
        # to see in the log-only internal message.
        _dlq_settle_failure_rig(mocker, aio_pika.exceptions.ChannelInvalidStateError())

        with pytest.raises(ConsumerCancelledError) as exc_info:
            await self._drive(servicer, mock_context, ACTION.ACTION_DISCARD)

        assert f"queue_name: {settings.settings.dead_letter_queue_name}" in str(
            exc_info.value
        )

    @pytest.mark.asyncio
    async def test_an_unrelated_action_failure_is_not_mapped(
        self, servicer, mock_context, mocker
    ):
        # A genuine internal bug in the DLQ path must still surface as
        # itself, or every server-side defect on this RPC would be reported
        # to operators as "reconnect and resume".
        _dlq_settle_failure_rig(mocker, ValueError("a genuine internal bug"))

        with pytest.raises(ValueError, match="a genuine internal bug"):
            await self._drive(servicer, mock_context, ACTION.ACTION_DISCARD)

    @pytest.mark.asyncio
    async def test_an_unrelated_action_failure_leaves_the_tracker_unmarked(
        self, servicer, mock_context, mocker
    ):
        tracker = _dlq_settle_failure_rig(mocker, ValueError("a genuine internal bug"))

        with pytest.raises(ValueError):
            await self._drive(servicer, mock_context, ACTION.ACTION_DISCARD)

        assert tracker.channel_dead is False

    @pytest.mark.asyncio
    async def test_a_healthy_action_leaves_the_tracker_unmarked(
        self, servicer, mock_context, mocker
    ):
        # The control arm: a DISCARD that settles cleanly reports its outcome
        # and leaves the browse cleanup on its ordinary path.
        tracker = _dlq_settle_failure_rig(mocker, None)

        responses = await self._drive(servicer, mock_context, ACTION.ACTION_DISCARD)

        assert responses[0].action_outcome.outcome == OUTCOME.OUTCOME_DISCARDED
        assert tracker.channel_dead is False
