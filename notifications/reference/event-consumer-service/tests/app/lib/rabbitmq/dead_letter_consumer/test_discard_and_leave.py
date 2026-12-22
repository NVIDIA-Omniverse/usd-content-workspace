# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the per-tag DISCARD and LEAVE actions on ``DeadLetterConsumer``.

These exercise the logic at the RabbitMQ layer: a real ``AckTracker`` holds the
(mock) dead-lettered message. No gRPC server is spun up (that is the
integration Subtask).
"""

import pytest

from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter_actions import ActionStatus
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer


class TestDiscard:
    """DISCARD acks (drops) the DLQ copy; no republish."""

    @pytest.mark.asyncio
    async def test_acks_the_dlq_copy_once(self, dead_lettered_message):
        tracker = AckTracker()
        tag = tracker.track(dead_lettered_message)

        await DeadLetterConsumer.discard(tracker, tag)

        dead_lettered_message.ack.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_does_not_nack(self, dead_lettered_message):
        tracker = AckTracker()
        tag = tracker.track(dead_lettered_message)

        await DeadLetterConsumer.discard(tracker, tag)

        dead_lettered_message.nack.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_discarded_status(self, dead_lettered_message):
        tracker = AckTracker()
        tag = tracker.track(dead_lettered_message)

        result = await DeadLetterConsumer.discard(tracker, tag)

        assert result.status is ActionStatus.DISCARDED

    @pytest.mark.asyncio
    async def test_unknown_tag_returns_unknown_status(self):
        tracker = AckTracker()

        result = await DeadLetterConsumer.discard(tracker, 999)

        assert result.status is ActionStatus.UNKNOWN_TAG


class TestLeave:
    """LEAVE nacks requeue=True; no ack, no republish."""

    @pytest.mark.asyncio
    async def test_nacks_with_requeue_true_once(self, dead_lettered_message):
        tracker = AckTracker()
        tag = tracker.track(dead_lettered_message)

        await DeadLetterConsumer.leave(tracker, tag)

        dead_lettered_message.nack.assert_awaited_once_with(requeue=True)

    @pytest.mark.asyncio
    async def test_does_not_ack(self, dead_lettered_message):
        tracker = AckTracker()
        tag = tracker.track(dead_lettered_message)

        await DeadLetterConsumer.leave(tracker, tag)

        dead_lettered_message.ack.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_left_status(self, dead_lettered_message):
        tracker = AckTracker()
        tag = tracker.track(dead_lettered_message)

        result = await DeadLetterConsumer.leave(tracker, tag)

        assert result.status is ActionStatus.LEFT

    @pytest.mark.asyncio
    async def test_unknown_tag_returns_unknown_status(self):
        tracker = AckTracker()

        result = await DeadLetterConsumer.leave(tracker, 999)

        assert result.status is ActionStatus.UNKNOWN_TAG
