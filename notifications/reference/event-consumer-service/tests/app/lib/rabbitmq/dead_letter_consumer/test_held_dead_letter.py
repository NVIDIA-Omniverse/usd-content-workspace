# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
``DeadLetterConsumer.held_dead_letter``: the dead letter a browse session
holds under a tag, decoded again for an access record, without settling it.
"""

from app.lib.rabbitmq import dead_letter_consumer as dead_letter_consumer_module
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer

#: A tag no tracker in these tests holds.
UNKNOWN_TAG = 999


class TestHeldDeadLetter:
    """It returns the decoded dead letter, or None, and never raises."""

    def test_returns_the_origin_queue(self, make_dead_lettered_message):
        tracker = AckTracker()
        tag = tracker.track(make_dead_lettered_message(queue="event-queue:orders"))

        assert DeadLetterConsumer.held_dead_letter(tracker, tag).origin_queue == (
            "event-queue:orders"
        )

    def test_returns_the_event_type_and_resource_id(self, dead_lettered_message):
        tracker = AckTracker()
        tag = tracker.track(dead_lettered_message)

        record = DeadLetterConsumer.held_dead_letter(tracker, tag)

        assert (record.event_type, record.resource_id) == (
            "asset.updated",
            "resource-123",
        )

    def test_returns_none_for_a_tag_the_session_does_not_hold(self):
        assert DeadLetterConsumer.held_dead_letter(AckTracker(), UNKNOWN_TAG) is None

    def test_returns_none_when_the_decode_fails(self, dead_lettered_message, mocker):
        mocker.patch.object(
            dead_letter_consumer_module,
            "decode_dead_lettered_message",
            side_effect=RuntimeError("decode failed"),
        )
        tracker = AckTracker()
        tag = tracker.track(dead_lettered_message)

        assert DeadLetterConsumer.held_dead_letter(tracker, tag) is None

    def test_leaves_the_dead_letter_held(self, dead_lettered_message):
        tracker = AckTracker()
        tag = tracker.track(dead_lettered_message)

        DeadLetterConsumer.held_dead_letter(tracker, tag)

        assert tracker.get(tag) is dead_lettered_message

    def test_settles_nothing(self, dead_lettered_message):
        tracker = AckTracker()
        tag = tracker.track(dead_lettered_message)

        DeadLetterConsumer.held_dead_letter(tracker, tag)

        assert (
            dead_lettered_message.ack.await_count
            + dead_lettered_message.nack.await_count
        ) == 0
