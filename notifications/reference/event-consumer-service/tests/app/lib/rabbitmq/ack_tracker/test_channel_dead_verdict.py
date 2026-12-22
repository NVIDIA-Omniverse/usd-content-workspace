# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The channel-dead verdict, and the settles that record it."""

import aio_pika
import pytest

from app.lib.rabbitmq.ack_tracker import AckTracker
from tests.app.lib.rabbitmq.ack_tracker.trackers import (
    SETTLE_METHOD,
    SETTLE_VERBS,
    mock_message,
    settle,
    tracker_whose_settle_fails,
)
from tests.fixtures.dead_channel import (
    builtin_connection_error,
    dead_channel_failures,
    unrelated_runtime_error,
)
from tests.fixtures.broker_returns import returns_of


class TestChannelDeadVerdict:
    """
    The tracker carries the session's channel-dead verdict.

    It is tracker state rather than a local of whoever noticed because the
    two sides that need it never meet: a client settle discovers the dead
    channel on the settle side of the servicer's merge, while the consume
    loop's cleanup -- which must act on that discovery -- runs in the
    consume generator, which the merge tears down by cancelling its pending
    read and so never sees the settle's error. The tracker is the one object
    both hold.
    """

    def test_a_fresh_tracker_reports_a_live_channel(self):
        # The default has to be False, not merely falsy-by-absence: every
        # ordinary stream cleanup reads this and must take the return path.
        assert AckTracker().channel_dead is False

    def test_marking_records_the_verdict(self):
        tracker = AckTracker()

        tracker.mark_channel_dead()

        assert tracker.channel_dead is True

    def test_marking_twice_is_idempotent(self):
        # Two settles can fail the same way in one session (a batch of nacks
        # against a channel the broker just killed), so the second mark must
        # be a no-op rather than an error or a toggle.
        tracker = AckTracker()

        tracker.mark_channel_dead()
        tracker.mark_channel_dead()

        assert tracker.channel_dead is True

    def test_the_verdict_is_read_only_from_outside(self):
        # The flag is monotonic by design -- nothing may un-mark a channel
        # the broker has closed -- so the only writer is mark_channel_dead().
        tracker = AckTracker()

        with pytest.raises(AttributeError):
            tracker.channel_dead = False

    def test_marking_is_synchronous(self):
        # Its writers -- ack(), requeue_failed() and nack() on a dead-channel
        # failure -- call this from an ``except`` clause, immediately before
        # re-raising, without awaiting it. A coroutine here would be silently
        # never awaited and the verdict would never land.
        assert AckTracker().mark_channel_dead() is None

    def test_tracking_is_unaffected_by_the_verdict(self):
        # Marking does not tear the registry down; it only changes what the
        # drains do with it. A delivery already in flight is still
        # addressable (the servicer's warning paths depend on that).
        tracker = AckTracker()
        tracker.track(mock_message(1))

        tracker.mark_channel_dead()

        assert tracker.in_flight_count == 1

    @pytest.mark.asyncio
    @SETTLE_VERBS
    async def test_a_settle_is_still_attempted_on_a_dead_channel(self, verb):
        # No settle is short-circuited on an already-marked tracker: a settle
        # discovers the death BY attempting it, and the error it raises is
        # what the servicer classifies for the client, so a settle that
        # quietly no-oped would end the stream with no error.
        tracker = AckTracker()
        message = mock_message(1)
        getattr(message, SETTLE_METHOD[verb]).side_effect = (
            aio_pika.exceptions.ChannelInvalidStateError("channel is closed")
        )
        tracker.track(message)
        tracker.mark_channel_dead()

        with pytest.raises(
            aio_pika.exceptions.ChannelInvalidStateError, match="channel is closed"
        ):
            await settle(tracker, verb)


class TestADeadChannelSettleMarksTheTracker:
    """
    ``ack``, ``requeue_failed`` and ``nack`` mark the tracker themselves
    when the broker call fails because the delivery's channel is dead
    (issue b.xr7).

    The settle side is the first to learn of the death whenever the client
    is settling at the moment of the kill. Its error reaches the servicer's
    ``merge``, which tears the consume generator down by cancelling that
    generator's pending read, and so schedules the generator's cleanup
    before the error reaches anything above the merge. The cleanup reads
    the verdict off this tracker, so the mark must be in place before the
    error leaves the tracker.
    """

    @pytest.mark.asyncio
    @SETTLE_VERBS
    @dead_channel_failures
    async def test_the_tracker_is_marked(self, verb, make_failure):
        failure = make_failure()
        tracker = tracker_whose_settle_fails(verb, failure)

        with pytest.raises(type(failure)):
            await settle(tracker, verb)

        assert tracker.channel_dead is True

    @pytest.mark.asyncio
    @SETTLE_VERBS
    @dead_channel_failures
    async def test_the_mark_is_in_place_when_the_callers_except_clause_runs(
        self, verb, make_failure
    ):
        # Ordering, not just the end state: the caller's except clause is the
        # first code the error reaches outside the tracker. A mark that was
        # deferred -- scheduled as a task, or left to whoever classifies the
        # error further up -- would pass the end-state assertion above while
        # still arriving after the consume generator's cleanup has read it.
        tracker = tracker_whose_settle_fails(verb, make_failure())
        seen_by_the_except_clause = []

        try:
            await settle(tracker, verb)
        except Exception:
            seen_by_the_except_clause.append(tracker.channel_dead)

        assert seen_by_the_except_clause == [True]

    @pytest.mark.asyncio
    @SETTLE_VERBS
    @dead_channel_failures
    async def test_the_same_exception_object_is_re_raised(self, verb, make_failure):
        # Not wrapped, not replaced: ``merge`` passes a source's error on as
        # the same object (its contract C2), and the servicer's
        # ``_dead_channel_mapped`` classifies it with a plain ``except``.
        failure = make_failure()
        tracker = tracker_whose_settle_fails(verb, failure)

        with pytest.raises(type(failure)) as exc_info:
            await settle(tracker, verb)

        assert exc_info.value is failure

    @pytest.mark.asyncio
    @SETTLE_VERBS
    @dead_channel_failures
    async def test_the_tag_leaves_the_tracker(self, verb, make_failure):
        # The pop still precedes the broker call, so a failed settle cannot
        # be settled a second time by a later client retry or by cleanup.
        failure = make_failure()
        tracker = tracker_whose_settle_fails(verb, failure)

        with pytest.raises(type(failure)):
            await settle(tracker, verb)

        assert tracker.in_flight_count == 0


class TestASettleThatDoesNotFindTheChannelDeadLeavesTheTrackerUnmarked:
    """
    The control arms for :class:`TestADeadChannelSettleMarksTheTracker`.

    A wrong mark is not harmless: the consume loop's cleanup would then skip
    the cancel and the returns on a channel that is still alive, leaving the
    consumer attached and the deliveries unacked against it.
    """

    @pytest.mark.asyncio
    @SETTLE_VERBS
    async def test_a_successful_settle(self, verb):
        tracker = AckTracker()
        tracker.track(mock_message(1))

        await settle(tracker, verb)

        assert tracker.channel_dead is False

    @pytest.mark.asyncio
    @SETTLE_VERBS
    async def test_an_unknown_tag(self, verb):
        tracker = AckTracker()

        with pytest.raises(KeyError):
            await settle(tracker, verb, tag=999)

        assert tracker.channel_dead is False

    @pytest.mark.asyncio
    @SETTLE_VERBS
    async def test_an_unknown_tag_never_reaches_the_broker(self, verb):
        # The pop raises before the broker call, so a stale tag from a client
        # that is behind settles nothing -- in particular not some other
        # delivery the tracker still holds.
        tracker = AckTracker()
        held = mock_message(1)
        tracker.track(held)

        with pytest.raises(KeyError):
            await settle(tracker, verb, tag=999)

        assert held.ack.await_count + returns_of(held) == 0

    @pytest.mark.asyncio
    @SETTLE_VERBS
    @pytest.mark.parametrize(
        "make_failure",
        [
            lambda: ValueError("a genuine internal bug"),
            # Each base class of a dead-channel class: the catch must name
            # the dead-channel classes, not what they inherit from.
            unrelated_runtime_error,
            builtin_connection_error,
        ],
        ids=["value_error", "runtime_error", "builtin_connection_error"],
    )
    async def test_an_unrelated_failure(self, verb, make_failure):
        failure = make_failure()
        tracker = tracker_whose_settle_fails(verb, failure)

        with pytest.raises(type(failure)):
            await settle(tracker, verb)

        assert tracker.channel_dead is False
