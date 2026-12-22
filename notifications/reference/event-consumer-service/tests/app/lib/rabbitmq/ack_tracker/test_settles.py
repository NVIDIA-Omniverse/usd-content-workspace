# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The single-delivery settles: ack, the failed requeue and the release."""

import pytest

from app.lib.rabbitmq.ack_tracker import AckTracker, requeue_as_failed
from tests.app.lib.rabbitmq.ack_tracker.trackers import mock_message
from tests.fixtures.broker_returns import returns_of


class TestAck:
    @pytest.mark.asyncio
    async def test_acks_the_message(self):
        tracker = AckTracker()
        msg = mock_message(1)
        tracker.track(msg)

        await tracker.ack(1)

        msg.ack.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_removes_from_in_flight(self):
        tracker = AckTracker()
        tracker.track(mock_message(1))

        await tracker.ack(1)

        assert tracker.in_flight_count == 0

    @pytest.mark.asyncio
    async def test_raises_key_error_for_unknown_tag(self):
        tracker = AckTracker()

        with pytest.raises(KeyError):
            await tracker.ack(999)


class TestRequeueAsFailed:
    """
    The one place a delivery goes back to the broker as a reject. RabbitMQ
    4.3 and later count a reject with requeue toward a quorum queue's
    delivery limit and a nack not at all, so the method is the contract.
    """

    @pytest.mark.asyncio
    async def test_rejects_the_message_with_requeue(self):
        # requeue=True must be passed explicitly: aio-pika's reject defaults
        # to requeue=False, which dead-letters the message at once. A call
        # that dropped the argument records reject() and fails here.
        msg = mock_message(1)

        await requeue_as_failed(msg)

        msg.reject.assert_awaited_once_with(requeue=True)

    @pytest.mark.asyncio
    async def test_never_nacks_the_message(self):
        msg = mock_message(1)

        await requeue_as_failed(msg)

        msg.nack.assert_not_awaited()


class TestRequeueFailed:
    """
    A client nack on a durable stream: the delivery goes back as failed, so
    it spends one unit of the queue's delivery limit on every supported
    RabbitMQ version. The unknown-tag and dead-channel contracts it shares
    with the other settles are pinned below, over all three.
    """

    @pytest.mark.asyncio
    async def test_rejects_the_message_with_requeue(self):
        tracker = AckTracker()
        msg = mock_message(1)
        tracker.track(msg)

        await tracker.requeue_failed(1)

        msg.reject.assert_awaited_once_with(requeue=True)

    @pytest.mark.asyncio
    async def test_never_nacks_the_message(self):
        tracker = AckTracker()
        msg = mock_message(1)
        tracker.track(msg)

        await tracker.requeue_failed(1)

        msg.nack.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_removes_from_in_flight(self):
        tracker = AckTracker()
        tracker.track(mock_message(1))

        await tracker.requeue_failed(1)

        assert tracker.in_flight_count == 0

    @pytest.mark.asyncio
    async def test_raises_key_error_for_an_already_requeued_tag(self):
        # The already-settled case a client repeat-nack hits. It must raise
        # rather than return a delivery the broker has already taken back.
        tracker = AckTracker()
        tracker.track(mock_message(1))
        await tracker.requeue_failed(1)

        with pytest.raises(KeyError):
            await tracker.requeue_failed(1)

    @pytest.mark.asyncio
    async def test_a_requeued_message_is_not_returned_again_by_the_drain(self):
        # The pop happens before the reject, so a client-nacked delivery is
        # gone from the registry by the time stream cleanup drains it.
        tracker = AckTracker()
        msg = mock_message(1)
        tracker.track(msg)

        await tracker.requeue_failed(1)
        await tracker.requeue_all_failed()

        assert returns_of(msg) == 1


class TestNack:
    @pytest.mark.asyncio
    async def test_nacks_the_message_with_requeue_by_default(self):
        # Every production caller -- the DLQ browse's LEAVE and its REPLAY
        # failures -- wants the dead letter back in the DLQ; an ack already
        # covers "drop and forget", so requeue must default on.
        tracker = AckTracker()
        msg = mock_message(1)
        tracker.track(msg)

        await tracker.nack(1)

        msg.nack.assert_awaited_once_with(requeue=True)

    @pytest.mark.asyncio
    async def test_never_rejects_the_message(self):
        # A DLQ return is a release, not a failed delivery: a reject would
        # spend the DLQ's own delivery limit on RabbitMQ 4.3 and later.
        tracker = AckTracker()
        msg = mock_message(1)
        tracker.track(msg)

        await tracker.nack(1)

        msg.reject.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_forwards_requeue_false(self):
        tracker = AckTracker()
        msg = mock_message(1)
        tracker.track(msg)

        await tracker.nack(1, requeue=False)

        msg.nack.assert_awaited_once_with(requeue=False)

    @pytest.mark.asyncio
    async def test_removes_from_in_flight(self):
        tracker = AckTracker()
        tracker.track(mock_message(1))

        await tracker.nack(1)

        assert tracker.in_flight_count == 0

    @pytest.mark.asyncio
    async def test_leaves_other_tags_in_flight(self):
        tracker = AckTracker()
        tracker.track(mock_message(1))
        msg2 = mock_message(2)
        tracker.track(msg2)

        await tracker.nack(1)

        assert tracker.in_flight_count == 1
        msg2.nack.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_raises_key_error_for_already_nacked_tag(self):
        # The already-settled case a repeated LEAVE hits. It must raise
        # rather than nack a delivery the broker has already taken back.
        tracker = AckTracker()
        tracker.track(mock_message(1))
        await tracker.nack(1)

        with pytest.raises(KeyError):
            await tracker.nack(1)

    @pytest.mark.asyncio
    async def test_nacked_message_is_not_nacked_again_by_nack_all(self):
        # The pop happens before the nack, so a nacked delivery is gone from
        # the registry by the time the browse's cleanup drains it.
        tracker = AckTracker()
        msg = mock_message(1)
        tracker.track(msg)

        await tracker.nack(1)
        await tracker.nack_all()

        msg.nack.assert_awaited_once_with(requeue=True)
