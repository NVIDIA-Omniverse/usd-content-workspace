# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The stream-end drains: the failed requeue and the DLQ release."""

import logging
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.lib.rabbitmq.ack_tracker import AckTracker
from tests.app.lib.rabbitmq.ack_tracker.trackers import (
    DRAIN_METHOD,
    DRAINS,
    SETTLE_VERBS,
    drain_tracker,
    mock_message,
    settle,
    track_dead_letter,
)
from tests.fixtures.exception_text import SENTINEL_EXCEPTION_TEXT, record_text
from tests.fixtures.broker_returns import returns_of


class TestNackAll:
    """The DLQ browse's drain: a release, so every dead letter goes back as a nack."""

    @pytest.mark.asyncio
    async def test_nacks_all_in_flight_messages(self):
        tracker = AckTracker()
        msg1 = mock_message(1)
        msg2 = mock_message(2)
        tracker.track(msg1)
        tracker.track(msg2)

        await tracker.nack_all()

        msg1.nack.assert_awaited_once_with(requeue=True)
        msg2.nack.assert_awaited_once_with(requeue=True)

    @pytest.mark.asyncio
    async def test_never_rejects_a_message(self):
        tracker = AckTracker()
        msg = mock_message(1)
        tracker.track(msg)

        await tracker.nack_all()

        msg.reject.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_clears_in_flight_after_nack(self):
        tracker = AckTracker()
        tracker.track(mock_message(1))

        await tracker.nack_all()

        assert tracker.in_flight_count == 0


class TestRequeueAllFailed:
    """
    A durable stream's cleanup drain: every delivery the client still held
    goes back as failed, so each spends one unit of its delivery limit.
    """

    @pytest.mark.asyncio
    async def test_rejects_all_in_flight_messages_with_requeue(self):
        tracker = AckTracker()
        msg1 = mock_message(1)
        msg2 = mock_message(2)
        tracker.track(msg1)
        tracker.track(msg2)

        await tracker.requeue_all_failed()

        msg1.reject.assert_awaited_once_with(requeue=True)
        msg2.reject.assert_awaited_once_with(requeue=True)

    @pytest.mark.asyncio
    async def test_never_nacks_a_message(self):
        tracker = AckTracker()
        msg = mock_message(1)
        tracker.track(msg)

        await tracker.requeue_all_failed()

        msg.nack.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_clears_in_flight(self):
        tracker = AckTracker()
        tracker.track(mock_message(1))

        await tracker.requeue_all_failed()

        assert tracker.in_flight_count == 0


class TestADrainSettleFailure:
    """
    A failed settle in either drain is logged at ERROR naming the delivery
    tag, with the traceback's frames and the exception's class, never its
    text, and the drain moves on. Both drains log the same text, so an
    operator's grep for it finds either.
    """

    #: The settle coroutine each drain sends through; its frame in the
    #: logged traceback shows the frames were kept.
    _SETTLE_FRAME = {"requeue_all_failed": "requeue_as_failed", "nack_all": "_release"}

    @pytest_asyncio.fixture(params=list(DRAIN_METHOD))
    async def failed_drain(self, request, caplog):
        # The failing delivery sits between two others, so one of them is
        # settled after it whichever end the drain pops from.
        drain = request.param
        tracker = AckTracker()
        first, failing, last = (mock_message(tag) for tag in (6, 7, 8))
        getattr(failing, DRAIN_METHOD[drain]).side_effect = Exception(
            SENTINEL_EXCEPTION_TEXT
        )
        for message in (first, failing, last):
            tracker.track(message)

        await drain_tracker(tracker, drain)

        (record,) = [
            r
            for r in caplog.records
            if r.getMessage().startswith("Failed to nack in-flight message")
        ]
        return SimpleNamespace(drain=drain, record=record, others=(first, last))

    @pytest.mark.asyncio
    async def test_names_the_delivery_tag(self, failed_drain):
        assert failed_drain.record.getMessage() == (
            "Failed to nack in-flight message with delivery_tag=7"
        )

    @pytest.mark.asyncio
    async def test_is_logged_at_error(self, failed_drain):
        assert failed_drain.record.levelno == logging.ERROR

    @pytest.mark.asyncio
    async def test_keeps_the_frames(self, failed_drain):
        frame = self._SETTLE_FRAME[failed_drain.drain]

        assert f"in {frame}" in failed_drain.record.exc_text

    @pytest.mark.asyncio
    async def test_holds_no_exception_text(self, failed_drain):
        assert SENTINEL_EXCEPTION_TEXT not in record_text(failed_drain.record)

    @pytest.mark.asyncio
    async def test_the_drain_settles_the_other_deliveries(self, failed_drain):
        assert [returns_of(m) for m in failed_drain.others] == [1, 1]


class TestADrainUnderConcurrentSettles:
    """
    Both drains run in a detached cleanup task and await once per message,
    so a client settle can land on the tracker during any of those awaits.
    Draining by popping is what makes that safe; iterating the live dict
    raised ``RuntimeError: dictionary changed size during iteration`` and
    abandoned every message the drain had not yet reached, unsettled.
    """

    @pytest.mark.asyncio
    @DRAINS
    async def test_completes_when_a_delivery_is_tracked_mid_drain(self, drain):
        # A message arriving during cleanup GROWS the registry mid-drain.
        # Asserted on the late message rather than on the absence of an
        # exception, so the test still means something if the failure mode
        # ever changes from RuntimeError to a silent early exit.
        tracker = AckTracker()
        method = DRAIN_METHOD[drain]
        late_message = mock_message(99)
        tracked_late = False

        async def _track_late_delivery(requeue=True):
            nonlocal tracked_late
            if tracked_late:
                return
            tracked_late = True
            tracker.track(late_message)

        for tag in (1, 2, 3):
            message = mock_message(tag)
            getattr(message, method).side_effect = _track_late_delivery
            tracker.track(message)

        await drain_tracker(tracker, drain)

        getattr(late_message, method).assert_awaited_once_with(requeue=True)
        assert tracker.in_flight_count == 0

    @pytest.mark.asyncio
    @DRAINS
    async def test_every_message_is_settled_exactly_once(self, drain):
        # A client ack landing during the drain must not leave a delivery
        # settled twice -- the pop-before-await ordering routes it to the
        # tracker's unknown-tag KeyError instead. The client targets a fixed
        # tag and tolerates the KeyError, so the test does not depend on the
        # order the drain happens to pop in; the exactly-once invariant
        # below holds either way.
        tracker = AckTracker()
        messages = {tag: mock_message(tag) for tag in (1, 2, 3)}
        client_ack_sent = False

        async def _client_acks_tag_two(requeue=True):
            nonlocal client_ack_sent
            if client_ack_sent:
                return
            client_ack_sent = True
            try:
                await tracker.ack(2)
            except KeyError:
                pass

        for message in messages.values():
            getattr(message, DRAIN_METHOD[drain]).side_effect = _client_acks_tag_two
            tracker.track(message)

        await drain_tracker(tracker, drain)

        assert tracker.in_flight_count == 0
        settle_counts = {
            tag: message.ack.await_count + returns_of(message)
            for tag, message in messages.items()
        }
        assert settle_counts == {1: 1, 2: 1, 3: 1}

    @pytest.mark.asyncio
    @DRAINS
    @SETTLE_VERBS
    async def test_a_drained_tag_is_unknown_to_a_later_client_settle(self, drain, verb):
        # The other direction: once the drain has popped a tag, a client
        # settle for it takes the KeyError path (which the servicer warns
        # about and skips) rather than settling a delivery the broker
        # already took back.
        tracker = AckTracker()
        tracker.track(mock_message(1))

        await drain_tracker(tracker, drain)

        with pytest.raises(KeyError):
            await settle(tracker, verb)


class TestADrainOnADeadChannel:
    """
    Both drains abandon their deliveries when the channel is known dead.

    The broker requeued every unacked delivery when it closed the channel,
    and the delivery tags died with that incarnation. Returning them is a
    guaranteed failure that logs one stack trace per outstanding delivery,
    on exactly the incident path.
    """

    @pytest.mark.asyncio
    @DRAINS
    async def test_no_message_is_handed_back(self, drain):
        tracker = AckTracker()
        messages = [mock_message(tag) for tag in (1, 2, 3)]
        for message in messages:
            tracker.track(message)
        tracker.mark_channel_dead()

        await drain_tracker(tracker, drain)

        assert [returns_of(m) for m in messages] == [0, 0, 0]

    @pytest.mark.asyncio
    @DRAINS
    async def test_no_message_is_acked_either(self, drain):
        # Abandoning is not a silent ack: the tracker touches the broker not
        # at all, and it is the broker's own channel-close requeue that
        # preserves the messages.
        tracker = AckTracker()
        message = mock_message(1)
        tracker.track(message)
        tracker.mark_channel_dead()

        await drain_tracker(tracker, drain)

        message.ack.assert_not_awaited()

    @pytest.mark.asyncio
    @DRAINS
    async def test_the_in_flight_registry_is_cleared(self, drain):
        # The registry must still be emptied, or the abandoned deliveries
        # keep the raw aio-pika messages (and their bodies) alive for as
        # long as anything holds the tracker.
        tracker = AckTracker()
        tracker.track(mock_message(1))
        tracker.mark_channel_dead()

        await drain_tracker(tracker, drain)

        assert tracker.in_flight_count == 0

    @pytest.mark.asyncio
    @DRAINS
    async def test_the_origin_queue_cache_is_cleared(self, drain):
        # The parallel DLQ-browse registry is evicted in lockstep on every
        # other settle path; the abandon path must not be the one that leaks
        # it.
        tracker = AckTracker()
        track_dead_letter(tracker, mock_message(1))
        tracker.mark_channel_dead()

        await drain_tracker(tracker, drain)

        assert tracker.origin_queue(1) is None

    @pytest.mark.asyncio
    @DRAINS
    async def test_a_live_channel_still_hands_back(self, drain):
        # The control arm. Without it the assertions above would pass for a
        # drain that had simply stopped returning anything at all.
        tracker = AckTracker()
        message = mock_message(1)
        tracker.track(message)

        await drain_tracker(tracker, drain)

        getattr(message, DRAIN_METHOD[drain]).assert_awaited_once_with(requeue=True)

    @pytest.mark.asyncio
    @DRAINS
    async def test_a_mark_that_lands_between_drains_stops_the_next_one(self, drain):
        # The flag is read at call time, not captured at construction: a
        # tracker that was live for one drain and is marked afterwards
        # abandons on the next. This is the ordering the cleanup task relies
        # on, since it reads the verdict inside the task rather than when
        # the task is scheduled.
        tracker = AckTracker()
        first = mock_message(1)
        tracker.track(first)

        await drain_tracker(tracker, drain)

        second = mock_message(2)
        tracker.track(second)
        tracker.mark_channel_dead()
        await drain_tracker(tracker, drain)

        assert (returns_of(first), returns_of(second)) == (1, 0)
