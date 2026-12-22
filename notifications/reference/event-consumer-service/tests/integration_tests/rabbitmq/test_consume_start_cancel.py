# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
A stream cancelled while its ``basic.consume`` is in flight, against a live
broker (issue b.sb5).

A stream's consumer is started by ``RabbitMQBase._start_consuming_from_queue``.
A client may end its stream at any moment, including the millisecond after it
received its reconnect token, while that ``basic.consume`` is still waiting
for the broker's ConsumeOk. That race has two outcomes, and this module rules
out both:

- **The channel closes.** aiormq answers a cancelled RPC by closing its whole
  channel. A pool channel packs up to ``client_limit`` streams at or below the
  packing target, more in the overflow band, so that ended the consumers of
  every other stream packed on it. The logs showed this outcome on 4 of about
  45 streams, across the predev and dev pods sampled.
- **The consumer is orphaned.** When the ConsumeOk landed just before the
  cancel, the tag was lost while the broker kept the consumer. Nothing read
  it, so it took the queue's next event and held it unacknowledged, out of
  reach of the client's token reconnect. This outcome was reproduced
  off-broker and is the likeliest cause of the failed predev reconnect runs,
  though their logs have not confirmed it.

The test cancels the caller once aiormq has registered the consumer and taken
the channel's RPC lock for the ``basic.consume``, which is the in-flight
window, and then reads what the broker says: the aiormq channel the consumer
started on still answers RPCs, the queue has no consumer, and an event published
afterwards waits on the queue for the next consumer.

Runs in CI's ``integration:`` job against each broker in the job's matrix,
with ``OMNI_EVENTS_REQUIRE_LIVE_BROKER=1``, so a missing broker fails hard;
skips cleanly where no broker is reachable.
"""

import asyncio
from types import SimpleNamespace

import aio_pika
import pytest
import pytest_asyncio

from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.fixtures.gated_consume import end_task, settle_reclaims
from tests.integration_tests.rabbitmq.owned_names import owned_name
from tests.integration_tests.rabbitmq.queue_counts import (
    consumer_count,
    wait_for_ready_count,
)

# A leftover queue from a run that died mid-test expires on its own.
_QUEUE_EXPIRES_MS = 60_000

# The ``basic.consume`` is in flight within a few loop turns of the caller
# starting. The bound only turns a start that never got there into a failure
# rather than a hang, so it sits far above any stall a loaded CI runner causes.
_IN_FLIGHT_TIMEOUT_S = 30.0


async def _until_the_consume_is_in_flight(underlay, tags_before, caller):
    """
    Yield to the loop until the ``basic.consume`` is in flight on ``underlay``.

    aiormq registers the consumer's tag in ``consumers`` before it sends the
    RPC, and holds the channel's RPC lock from sending the frame until the
    ConsumeOk is read. Both together put the cancel inside the round trip.

    :returns: Whether the window was reached, rather than missed because the
        caller already had its tag, or not reached before the bound.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _IN_FLIGHT_TIMEOUT_S
    while True:
        # Checked after every wake and before the deadline, so a stall that
        # spans the deadline still sees a window that opened.
        registered = set(underlay.consumers) - tags_before
        if registered and underlay.lock.locked():
            return True
        if caller.done() or loop.time() >= deadline:
            return False
        await asyncio.sleep(0)


async def _a_round_trip_succeeds(underlay, queue_name):
    """Whether ``underlay`` still answers an RPC."""
    try:
        await underlay.queue_declare(queue_name, passive=True)
    except Exception:  # noqa: BLE001 - any failure means the channel is gone
        return False
    return True


@pytest_asyncio.fixture
async def cancelled_mid_consume(live_broker_connection):
    """
    Start a consumer on a fresh queue, cancel the caller while its
    ``basic.consume`` is in flight, and record what the broker shows once the
    service has finished reacting.
    """
    connection = live_broker_connection
    queue_name = owned_name("consume-start-cancel")
    channel = await connection.channel()
    probe_channel = await connection.channel()
    try:
        # The shape production declares a non-durable stream's queue with.
        queue = await channel.declare_queue(
            queue_name,
            durable=True,
            auto_delete=False,
            arguments={"x-queue-type": "classic", "x-expires": _QUEUE_EXPIRES_MS},
        )
        underlay = await channel.get_underlay_channel()
        tags_before = set(underlay.consumers)

        caller = asyncio.ensure_future(RabbitMQBase._start_consuming_from_queue(queue))
        in_flight_at_cancel = await _until_the_consume_is_in_flight(
            underlay, tags_before, caller
        )
        caller.cancel()
        await end_task(caller, "the cancelled caller did not end")
        await settle_reclaims()

        channel_answers = await _a_round_trip_succeeds(underlay, queue_name)
        consumers = await consumer_count(probe_channel, queue_name)
        await probe_channel.default_exchange.publish(
            aio_pika.Message(body=b"published after the stream ended"),
            routing_key=queue_name,
        )
        ready = await wait_for_ready_count(probe_channel, queue_name, 1)

        return SimpleNamespace(
            in_flight_at_cancel=in_flight_at_cancel,
            caller_cancelled=caller.cancelled(),
            channel_answers=channel_answers,
            consumers=consumers,
            ready=ready,
        )
    finally:
        await probe_channel.queue_delete(queue_name)
        await probe_channel.close()
        await channel.close()


@pytest.mark.asyncio
class TestAStreamCancelledWhileItsConsumerStarts:
    async def test_the_cancel_lands_while_the_consume_is_in_flight(
        self, cancelled_mid_consume
    ):
        # Guards the tests below: a cancel before the RPC was sent, or after
        # the caller already had its tag, is not the case under test.
        assert cancelled_mid_consume.in_flight_at_cancel

    async def test_the_caller_ends_cancelled(self, cancelled_mid_consume):
        assert cancelled_mid_consume.caller_cancelled

    async def test_the_channel_still_answers_rpcs(self, cancelled_mid_consume):
        # The probe goes to the aiormq channel captured before the cancel,
        # not to the aio-pika wrapper: a RobustChannel reopens within a
        # fraction of a second, so the wrapper's ``is_closed`` could read
        # False again on a channel that had been closed, while a closed
        # underlay never answers again.
        assert cancelled_mid_consume.channel_answers

    async def test_the_queue_is_left_without_a_consumer(self, cancelled_mid_consume):
        assert cancelled_mid_consume.consumers == 0

    async def test_an_event_published_afterwards_waits_on_the_queue(
        self, cancelled_mid_consume
    ):
        # An orphaned consumer would take it and hold it unacknowledged, out
        # of reach of the client's token reconnect.
        assert cancelled_mid_consume.ready == 1
