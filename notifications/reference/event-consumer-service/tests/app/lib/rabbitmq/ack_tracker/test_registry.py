# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the tracker holds: its in-flight deliveries and their dead-letter facts."""

import aio_pika
import pytest

from app.lib.rabbitmq.ack_tracker import AckTracker
from tests.app.lib.rabbitmq.ack_tracker.trackers import (
    DRAIN_METHOD,
    DRAINS,
    SETTLE_METHOD,
    SETTLE_VERBS,
    drain_tracker,
    mock_message,
    settle,
    track_dead_letter,
)


class TestTrack:
    def test_returns_delivery_tag(self):
        tracker = AckTracker()
        msg = mock_message(42)

        tag = tracker.track(msg)

        assert tag == 42

    def test_increments_in_flight_count(self):
        tracker = AckTracker()

        tracker.track(mock_message(1))
        tracker.track(mock_message(2))

        assert tracker.in_flight_count == 2


class TestOriginQueue:
    def test_returns_the_described_origin_queue(self):
        tracker = AckTracker()

        track_dead_letter(tracker, mock_message(1), origin_queue="origin-queue")

        assert tracker.origin_queue(1) == "origin-queue"

    def test_returns_none_when_tracked_but_not_described(self):
        # The window between the browse's track and its describe: with no
        # origin queue cached, a REPLAY naming the tag is skipped as unknown.
        tracker = AckTracker()
        tracker.track(mock_message(1))

        assert tracker.origin_queue(1) is None

    def test_returns_none_for_unknown_tag(self):
        tracker = AckTracker()

        assert tracker.origin_queue(999) is None

    @pytest.mark.asyncio
    @SETTLE_VERBS
    async def test_evicted_after_a_settle(self, verb):
        tracker = AckTracker()
        track_dead_letter(tracker, mock_message(1))

        await settle(tracker, verb)

        assert tracker.origin_queue(1) is None

    @pytest.mark.asyncio
    @DRAINS
    async def test_cleared_after_a_drain(self, drain):
        tracker = AckTracker()
        track_dead_letter(tracker, mock_message(1), origin_queue="queue-a")
        track_dead_letter(tracker, mock_message(2), origin_queue="queue-b")

        await drain_tracker(tracker, drain)

        assert (tracker.origin_queue(1), tracker.origin_queue(2)) == (None, None)


class TestDescribeDeadLetter:
    """
    The only writer of a dead letter's origin queue and replayability, and
    only for a tag already tracked, so neither fact can outlive its in-flight
    entry.
    """

    def test_records_an_empty_origin_queue(self):
        # A direct publish to the dead-letter exchange has no x-death. Its ""
        # must be cached, not dropped: a REPLAY of a tag with nothing cached
        # is skipped as unknown, so the operator would get no outcome.
        tracker = AckTracker()

        track_dead_letter(tracker, mock_message(1), origin_queue="")

        assert tracker.origin_queue(1) == ""

    def test_records_the_origin_queue_of_a_tag_that_cannot_be_replayed(self):
        # The refusal path still needs the tag to resolve: REPLAY skips a tag
        # with no cached origin queue as unknown before it reaches the
        # replayability check.
        tracker = AckTracker()

        track_dead_letter(tracker, mock_message(1), replayable=False)

        assert tracker.origin_queue(1) == "origin-queue"

    def test_an_untracked_tag_records_no_origin_queue(self):
        tracker = AckTracker()

        with pytest.raises(KeyError):
            tracker.describe_dead_letter(1, "origin-queue", replayable=False)

        assert tracker.origin_queue(1) is None

    def test_an_untracked_tag_records_no_replayability_mark(self):
        tracker = AckTracker()

        with pytest.raises(KeyError):
            tracker.describe_dead_letter(1, "origin-queue", replayable=False)

        assert tracker.is_replayable(1) is True

    def test_an_untracked_tag_is_not_tracked_by_the_attempt(self):
        tracker = AckTracker()

        with pytest.raises(KeyError):
            tracker.describe_dead_letter(1, "origin-queue", replayable=False)

        assert tracker.in_flight_count == 0

    @pytest.mark.asyncio
    async def test_a_settled_tag_raises_key_error(self):
        # Settled is untracked: a late describe cannot resurrect a fact for a
        # delivery the tracker no longer holds.
        tracker = AckTracker()
        tracker.track(mock_message(1))
        await tracker.ack(1)

        with pytest.raises(KeyError):
            tracker.describe_dead_letter(1, "origin-queue", replayable=True)


class TestIsReplayable:
    """
    The per-tag "cannot be replayed" mark the DLQ browse sets on a dead
    letter whose body could not be decoded, and every settle path clears.
    """

    def test_a_tag_described_as_replayable_is_replayable(self):
        tracker = AckTracker()

        track_dead_letter(tracker, mock_message(1), replayable=True)

        assert tracker.is_replayable(1) is True

    def test_a_tag_described_as_not_replayable_is_not_replayable(self):
        tracker = AckTracker()

        track_dead_letter(tracker, mock_message(1), replayable=False)

        assert tracker.is_replayable(1) is False

    def test_the_mark_is_per_tag(self):
        tracker = AckTracker()
        track_dead_letter(tracker, mock_message(1), replayable=False)

        track_dead_letter(tracker, mock_message(2))

        assert tracker.is_replayable(2) is True

    def test_an_unknown_tag_is_replayable(self):
        # Unknown tags are the caller's to detect, through origin_queue() or
        # get(); this answers only the replayability question.
        assert AckTracker().is_replayable(999) is True

    @pytest.mark.asyncio
    @SETTLE_VERBS
    async def test_the_mark_is_cleared_by_a_settle(self, verb):
        tracker = AckTracker()
        track_dead_letter(tracker, mock_message(1), replayable=False)

        await settle(tracker, verb)

        assert tracker.is_replayable(1) is True

    @pytest.mark.asyncio
    @DRAINS
    async def test_the_mark_is_cleared_by_a_drain_on_a_live_channel(self, drain):
        tracker = AckTracker()
        track_dead_letter(tracker, mock_message(1), replayable=False)

        await drain_tracker(tracker, drain)

        assert tracker.is_replayable(1) is True

    @pytest.mark.asyncio
    @DRAINS
    async def test_the_mark_is_cleared_when_a_drain_settle_fails(self, drain):
        # The live branch logs a failing settle and moves on; the mark goes
        # with the in-flight entry either way.
        tracker = AckTracker()
        message = mock_message(1)
        getattr(message, DRAIN_METHOD[drain]).side_effect = Exception("connection lost")
        track_dead_letter(tracker, message, replayable=False)

        await drain_tracker(tracker, drain)

        assert tracker.is_replayable(1) is True

    @pytest.mark.asyncio
    @DRAINS
    async def test_the_mark_is_cleared_by_a_drain_on_a_dead_channel(self, drain):
        tracker = AckTracker()
        track_dead_letter(tracker, mock_message(1), replayable=False)
        tracker.mark_channel_dead()

        await drain_tracker(tracker, drain)

        assert tracker.is_replayable(1) is True

    @pytest.mark.asyncio
    @SETTLE_VERBS
    async def test_the_mark_is_cleared_when_the_settle_finds_the_channel_dead(
        self, verb
    ):
        # The mark is cleared with the pop, before the broker call, so a
        # settle that fails still leaves no mark behind.
        tracker = AckTracker()
        message = mock_message(1)
        getattr(message, SETTLE_METHOD[verb]).side_effect = (
            aio_pika.exceptions.ChannelInvalidStateError("channel is closed")
        )
        track_dead_letter(tracker, message, replayable=False)

        with pytest.raises(aio_pika.exceptions.ChannelInvalidStateError):
            await settle(tracker, verb)

        assert tracker.is_replayable(1) is True
