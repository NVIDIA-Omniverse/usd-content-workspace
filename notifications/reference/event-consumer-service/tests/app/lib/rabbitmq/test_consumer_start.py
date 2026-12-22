# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for the delivery buffer a consumer starts with, and for the reclaim
of a consumer whose stream ended while the consumer was starting
(issue b.sb5).

The reclaim is driven here with a stand-in start task and injected cancel and
nack steps. How ``_start_consuming_from_queue`` hands a start to it, and how
its delivery callback treats a sealed buffer, are covered in
``rabbitmq_base/test_consumer_lifecycle.py``.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from app.lib.queue_names import redact_queue_name
from app.lib.rabbitmq import consumer_start
from app.lib.rabbitmq.consumer_start import DeliveryBuffer, reclaim_after_cancel
from tests.fixtures.gated_consume import end_task, settle_reclaims, within_deadline
from tests.fixtures.reconnect_token import NON_DURABLE_QUEUE_NAME, RECONNECT_TOKEN

_CONSUMER_TAG = "ctag-started-late"


class TestDeliveryBuffer:
    """The buffer's seal is one-way and can be applied any number of times."""

    def test_starts_unsealed(self):
        assert DeliveryBuffer().sealed is False

    def test_seal_seals_it(self):
        buffer = DeliveryBuffer()

        buffer.seal()

        assert buffer.sealed is True

    def test_sealing_twice_leaves_it_sealed(self):
        # Every drain seals first, and a stream's buffer can be drained twice:
        # by an authorization failure, then by the loop's cleanup.
        buffer = DeliveryBuffer()
        buffer.seal()

        buffer.seal()

        assert buffer.sealed is True


class _StartRig:
    """
    A stand-in for the task running ``queue.consume``, plus the reclaim's
    injected steps.

    The start waits on a gate, then returns ``_CONSUMER_TAG`` or raises the
    failure it was given. ``steps`` records the order of the cancel and the
    nack.
    """

    def __init__(self):
        self.queue = MagicMock()
        self.queue.name = NON_DURABLE_QUEUE_NAME
        self.messages_queue = DeliveryBuffer()
        self.steps = []
        self.cancel_consumer = AsyncMock(
            side_effect=lambda *_args: self.steps.append("cancel")
        )
        self.nack_prefetched = AsyncMock(
            side_effect=lambda *_args: self.steps.append("nack")
        )
        self._gate = asyncio.Event()
        self._failure = None
        self.start = asyncio.ensure_future(self._consume())

    async def _consume(self):
        await self._gate.wait()
        if self._failure is not None:
            raise self._failure
        return _CONSUMER_TAG

    def finish_start(self, failure=None):
        self._failure = failure
        self._gate.set()

    def reclaim(self):
        return reclaim_after_cancel(
            self.start,
            self.queue,
            self.messages_queue,
            cancel_consumer=self.cancel_consumer,
            nack_prefetched=self.nack_prefetched,
        )


@pytest_asyncio.fixture
async def rig():
    rig = _StartRig()
    yield rig
    # Leave nothing pending on the test's loop.
    rig.finish_start()
    await end_task(rig.start, "the stand-in start did not finish")
    await settle_reclaims()


@pytest.mark.asyncio
class TestReclaimAfterCancel:
    """The reclaim is held in the module's registry for exactly its lifetime."""

    async def test_holds_the_reclaim_while_it_is_pending(self, rig):
        reclaim = rig.reclaim()

        assert reclaim in consumer_start._reclaim_tasks

    async def test_releases_the_reclaim_once_it_is_done(self, rig):
        reclaim = rig.reclaim()
        rig.finish_start()
        await end_task(reclaim, "the reclaim did not finish")

        assert reclaim not in consumer_start._reclaim_tasks


@pytest_asyncio.fixture
async def reclaimed(rig):
    """A reclaim whose start returned a tag, run to completion."""
    reclaim = rig.reclaim()
    rig.finish_start()
    await end_task(reclaim, "the reclaim did not finish")
    return rig


@pytest.mark.asyncio
class TestReclaim:
    """What the reclaim does once the start it was handed finishes."""

    async def test_cancels_the_consumer_the_start_registered(self, reclaimed):
        reclaimed.cancel_consumer.assert_awaited_once_with(
            _CONSUMER_TAG, reclaimed.queue
        )

    async def test_nacks_the_buffer_the_consumer_fed(self, reclaimed):
        reclaimed.nack_prefetched.assert_awaited_once_with(reclaimed.messages_queue)

    async def test_cancels_the_consumer_before_it_nacks(self, reclaimed):
        # A delivery nacked while its consumer is still registered is
        # redelivered to that same consumer, back into the unread buffer.
        assert reclaimed.steps == ["cancel", "nack"]

    async def test_cancels_only_once_the_start_has_finished(self, rig):
        start_done_at_cancel = []
        rig.cancel_consumer.side_effect = lambda *_args: start_done_at_cancel.append(
            rig.start.done()
        )
        reclaim = rig.reclaim()
        rig.finish_start()
        await end_task(reclaim, "the reclaim did not finish")

        assert start_done_at_cancel == [True]

    async def test_does_nothing_for_a_start_that_failed(self, rig):
        reclaim = rig.reclaim()
        rig.finish_start(failure=RuntimeError("the consume failed"))
        await end_task(reclaim, "the reclaim did not finish")

        assert rig.steps == []

    async def test_does_nothing_for_a_start_that_was_cancelled(self, rig):
        reclaim = rig.reclaim()
        rig.start.cancel()
        await end_task(reclaim, "the reclaim did not finish")

        assert rig.steps == []

    async def test_a_cancelled_reclaim_leaves_the_start_running(self, rig):
        # An event-loop shutdown cancels the reclaim. That must not reach the
        # basic.consume RPC, which aiormq would answer by closing the channel.
        reclaim = rig.reclaim()
        await asyncio.sleep(0)
        reclaim.cancel()
        await end_task(reclaim, "the cancelled reclaim did not end")

        assert not rig.start.done()


@pytest_asyncio.fixture
async def reclaim_records(rig, caplog):
    """The reclaim module's records for a start that returned a tag."""
    with caplog.at_level(logging.DEBUG, logger=consumer_start.logger.name):
        reclaim = rig.reclaim()
        rig.finish_start()
        await within_deadline(reclaim, "the reclaim did not finish")
    return [r for r in caplog.records if r.name == consumer_start.logger.name]


@pytest.mark.asyncio
class TestReclaimLog:
    """
    The reclaim writes one DEBUG line, which names the queue only in its
    redacted form: a non-durable queue's name embeds the reconnect token.
    """

    async def test_writes_one_line_at_debug(self, reclaim_records):
        assert [r.levelno for r in reclaim_records] == [logging.DEBUG]

    async def test_says_the_consumer_started_after_its_stream_ended(
        self, reclaim_records
    ):
        (record,) = reclaim_records

        assert record.getMessage() == (
            f"Consumer on queue {redact_queue_name(NON_DURABLE_QUEUE_NAME)} "
            "started after its stream ended; cancelling it and requeueing its "
            "buffered deliveries"
        )

    async def test_does_not_carry_the_reconnect_token(self, reclaim_records):
        assert not any(RECONNECT_TOKEN in r.getMessage() for r in reclaim_records)

    async def test_writes_nothing_for_a_start_that_failed(self, rig, caplog):
        with caplog.at_level(logging.DEBUG, logger=consumer_start.logger.name):
            reclaim = rig.reclaim()
            rig.finish_start(failure=RuntimeError("the consume failed"))
            await end_task(reclaim, "the reclaim did not finish")

        assert [r for r in caplog.records if r.name == consumer_start.logger.name] == []
