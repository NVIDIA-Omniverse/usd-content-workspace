# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deliveries, settle and drain drivers shared by the ``AckTracker`` tests."""

from unittest.mock import AsyncMock

import pytest

from app.lib.rabbitmq.ack_tracker import AckTracker


def mock_message(delivery_tag: int) -> AsyncMock:
    msg = AsyncMock()
    msg.delivery_tag = delivery_tag
    return msg


#: Each settle the tracker offers, and the message method it sends to the
#: broker: a client nack on a durable stream goes back as a reject, and the
#: DLQ browse's release as a nack.
SETTLE_METHOD = {"ack": "ack", "requeue_failed": "reject", "nack": "nack"}
SETTLE_VERBS = pytest.mark.parametrize("verb", list(SETTLE_METHOD))

#: Each drain, and the message method it sends for every delivery it returns.
DRAIN_METHOD = {"requeue_all_failed": "reject", "nack_all": "nack"}
DRAINS = pytest.mark.parametrize("drain", list(DRAIN_METHOD))


async def settle(tracker, verb, tag=1):
    await getattr(tracker, verb)(tag)


async def drain_tracker(tracker, drain):
    await getattr(tracker, drain)()


def track_dead_letter(tracker, message, origin_queue="origin-queue", replayable=True):
    """Track ``message`` and record its dead-letter facts, as the browse does."""
    tag = tracker.track(message)
    tracker.describe_dead_letter(tag, origin_queue, replayable=replayable)
    return tag


def tracker_whose_settle_fails(verb, failure, tag=1):
    """A tracker holding one delivery whose settle by ``verb`` raises ``failure``."""
    tracker = AckTracker()
    message = mock_message(tag)
    getattr(message, SETTLE_METHOD[verb]).side_effect = failure
    tracker.track(message)
    return tracker
