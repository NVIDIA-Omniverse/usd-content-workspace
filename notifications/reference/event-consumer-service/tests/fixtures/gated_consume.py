# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
A queue double whose ``basic.consume`` the test holds in flight, for the tests
that end a stream while its consumer is still starting (issue b.sb5).

aiormq registers a consumer's delivery callback before it sends
``basic.consume``, then waits for the broker's ConsumeOk. A stream that ends
inside that wait must not cancel the RPC, because aiormq answers a cancelled
RPC by closing the whole channel and every stream packed on it. Nor may it
leave behind the consumer the RPC registers, which would take the queue's
events and hold them unacknowledged where no reconnect can reach them.
:class:`GatedPumpedQueue` models that wait as a gate the test opens, so a test
can land a cancellation on either side of the ConsumeOk. It also models a
delivery that reaches the callback only after the consumer's ``basic.cancel``
has returned, for the tests of the sealed delivery buffer.

Shared by the consume-loop tests in ``tests/app/lib/rabbitmq``, the gRPC
servicer tests and the live-broker test of the same race, which cannot import
from each other. The live-broker test uses only the waiting helpers.
"""

import asyncio
from unittest.mock import AsyncMock

import aio_pika
import pytest

from app.lib.rabbitmq import consumer_start
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.consumer_liveness import PUMP_CONSUMER_TAG, PumpedQueue

# Every wait here is for a step that takes a few event-loop turns, or one
# broker round trip against a live broker. The bound only turns a hang into a
# named failure, so it sits far above any stall a loaded CI runner can cause.
HANG_GUARD_S = 30.0


def a_delivery(delivery_tag=1):
    """A delivery whose ``ack``, ``nack`` and ``reject`` are spies."""
    message = AsyncMock(spec=aio_pika.abc.AbstractIncomingMessage)
    message.delivery_tag = delivery_tag
    return message


def late_delivery_witness(queue, mocker):
    """
    Record, as each late delivery reaches ``queue``'s callback, how many times
    a buffer had been drained by then.

    One drain before the arrival is what makes the delivery late: before the
    seal it would have stayed in the drained buffer, unsettled.

    :param queue: The :class:`GatedPumpedQueue` whose late deliveries to watch.
    :param mocker: The test's ``mocker``, which undoes the spy.
    :returns: The list the counts are appended to, one per late delivery.
    """
    drain = mocker.spy(RabbitMQBase, "_nack_prefetched_messages")
    drains_at_arrival = []
    queue.on_late_arrival = lambda: drains_at_arrival.append(drain.await_count)
    return drains_at_arrival


class GatedPumpedQueue(PumpedQueue):
    """
    A :class:`PumpedQueue` whose ``consume`` waits on a gate before it returns.

    ``consume`` registers the delivery callback first, as aiormq does, sets
    ``consuming`` and then waits. :meth:`open_gate` stands for the broker's
    ConsumeOk or, given a failure, for the RPC failing. ``returned`` is set as
    ``consume`` returns its tag, the moment the ConsumeOk has been processed.
    ``consume_cancelled`` records whether anything cancelled the RPC, which
    the service must never do.

    ``cancel`` is the ``basic.cancel``. The broker may have deliveries in
    flight to the consumer when it processes the cancel, and two doubles of
    those exist:

    - :meth:`deliver_during_cancel` hands a delivery to the callback before
      the cancel returns: one whose callback had already run by then.
    - :meth:`deliver_late_during_cancel` hands it over the way aiormq and
      aio-pika do, through two scheduled tasks: aiormq's ``_on_deliver_frame``
      schedules aio-pika's ``consumer``, which schedules the callback and
      awaits it. The cancel returns first, so the callback runs a few loop
      turns after it, possibly after the buffer was drained.
      :meth:`settle_late_deliveries` waits for those hand-overs.
    """

    def __init__(self, name):
        super().__init__(name)
        self.cancel = AsyncMock(side_effect=self._cancel)
        self.returned = asyncio.Event()
        self.consume_cancelled = False
        self._gate = asyncio.Event()
        self._failure = None
        self._arriving = []
        self._arriving_late = []
        self._late_hand_overs = []
        # Called as each late delivery reaches the callback, so a test can
        # record what had already happened by then.
        self.on_late_arrival = None

    async def consume(self, callback):
        self.deliver = callback
        self.consuming.set()
        try:
            await self._gate.wait()
        except asyncio.CancelledError:
            self.consume_cancelled = True
            raise
        if self._failure is not None:
            raise self._failure
        self.returned.set()
        return PUMP_CONSUMER_TAG

    def open_gate(self, failure=None):
        """Let ``consume`` finish: return the tag, or raise ``failure``."""
        self._failure = failure
        self._gate.set()

    def deliver_during_cancel(self, message):
        """Have ``message`` delivered while the ``basic.cancel`` is in flight."""
        self._arriving.append(message)

    def deliver_late_during_cancel(self, message):
        """
        Have ``message`` reach the callback after the ``basic.cancel`` has
        returned, through the two scheduled tasks a real delivery takes.
        """
        self._arriving_late.append(message)

    async def settle_late_deliveries(self):
        """Wait until every late delivery has been through the callback."""
        if self._late_hand_overs:
            await within_deadline(
                asyncio.gather(*self._late_hand_overs),
                "a late delivery did not reach the callback",
            )

    async def _cancel(self, _consumer_tag):
        arriving, self._arriving = self._arriving, []
        for message in arriving:
            await self.deliver(message)
        late, self._arriving_late = self._arriving_late, []
        for message in late:
            self._late_hand_overs.append(
                asyncio.ensure_future(self._hand_over(message))
            )

    async def _hand_over(self, message):
        # aio-pika's ``consumer``: schedule the callback, then await it.
        await asyncio.ensure_future(self._deliver_late(message))

    async def _deliver_late(self, message):
        if self.on_late_arrival is not None:
            self.on_late_arrival()
        await self.deliver(message)


async def within_deadline(awaitable, what):
    """Await ``awaitable``, failing by name rather than hanging the suite."""
    try:
        return await asyncio.wait_for(awaitable, timeout=HANG_GUARD_S)
    except asyncio.TimeoutError:
        pytest.fail(f"{what} within {HANG_GUARD_S}s")


async def end_task(task, what):
    """
    Wait for ``task`` to finish without raising its outcome, bounded.

    For a task the test cancelled: the test reads ``task.cancelled()``
    afterwards rather than catching the ``CancelledError`` here.
    """
    await within_deadline(asyncio.wait({task}), what)


async def cancel_the_first_read_as_the_consume_completes(gen, queue):
    """
    Cancel a consume loop's first read in the same loop turn as its
    ``basic.consume`` gets the ConsumeOk.

    Before the fix the consume ran inside the loop's own task, so this cancel
    was thrown in with the tag already in hand and the tag was lost while the
    broker kept the consumer. That orphan was reproduced off-broker and is the
    likeliest cause of the failed predev reconnect runs, though their logs
    have not confirmed it.

    :param gen: The consume loop's generator, not yet started.
    :param queue: The :class:`GatedPumpedQueue` the loop consumes from.
    :returns: The cancelled read, finished.
    """
    return await _cancel_the_first_read(gen, queue, wait_for_the_return=False)


async def cancel_the_first_read_once_the_consume_returns(gen, queue):
    """
    Cancel a consume loop's first read after its ``basic.consume`` returned
    the tag but before the loop resumed with it.

    The loop is cancelled before it ever holds the tag, so its own cleanup
    has nothing to cancel.

    :param gen: The consume loop's generator, not yet started.
    :param queue: The :class:`GatedPumpedQueue` the loop consumes from.
    :returns: The cancelled read, finished.
    """
    return await _cancel_the_first_read(gen, queue, wait_for_the_return=True)


async def _cancel_the_first_read(gen, queue, *, wait_for_the_return):
    read = asyncio.ensure_future(anext(gen))
    await within_deadline(
        queue.consuming.wait(), "the consume loop did not start its consumer"
    )
    queue.open_gate()
    if wait_for_the_return:
        await within_deadline(queue.returned.wait(), "the consume did not return")
    read.cancel()
    await end_task(read, "the cancelled consume loop did not end")
    return read


# Both windows around the ConsumeOk in which a consume loop can be cancelled
# before it holds its tag, for a test to parametrize over.
FIRST_READ_CANCELS = pytest.mark.parametrize(
    "cancel_the_first_read",
    [
        cancel_the_first_read_as_the_consume_completes,
        cancel_the_first_read_once_the_consume_returns,
    ],
    ids=["as_the_consume_completes", "once_the_consume_has_returned"],
)


async def close_a_loop_holding_its_consumer(gen, queue, first_delivery):
    """
    End a consume loop that holds its consumer tag, the ordinary way: the loop
    yields ``first_delivery`` and the client then goes away.

    The loop's own cleanup then cancels the consumer and drains its buffer.

    :param gen: The consume loop's generator, not yet started.
    :param queue: The :class:`GatedPumpedQueue` the loop consumes from.
    :param first_delivery: A delivery the loop can yield.
    :returns: What the loop yielded.
    """
    queue.open_gate()
    read = asyncio.ensure_future(anext(gen))
    await within_deadline(
        queue.consuming.wait(), "the consume loop did not start its consumer"
    )
    await queue.deliver(first_delivery)
    record = await within_deadline(
        read, "the consume loop did not yield its first delivery"
    )
    await gen.aclose()
    return record


async def settle_reclaims():
    """
    Wait for every consumer reclaim scheduled on the running loop to finish.

    Reads the reclaim registry, which holds each reclaim from the moment it is
    scheduled until it finishes, so nothing a cancelled start handed off is
    missed. Reclaims of other loops are skipped: a test's loop closes with the
    test, so a reclaim left on an earlier one never finishes.
    """
    loop = asyncio.get_running_loop()
    reclaims = [
        task for task in consumer_start._reclaim_tasks if task.get_loop() is loop
    ]
    if reclaims:
        await within_deadline(
            asyncio.gather(*reclaims), "a consumer reclaim did not finish"
        )
