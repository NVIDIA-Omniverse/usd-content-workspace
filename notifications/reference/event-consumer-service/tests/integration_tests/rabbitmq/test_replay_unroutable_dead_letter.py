# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REAL-broker test for a REPLAY whose republish the broker cannot route.

The browse channel REPLAY republishes on is in publisher-confirm mode and,
like every pool channel, opened with aio-pika's default
``on_return_raises=False``. On such a channel an unroutable mandatory publish
does not raise: the broker returns the message and the publish resolves with
it. A REPLAY that took that plain return for success would ack the DLQ copy
of a message the broker had just dropped. This module drives both ways a
REPLAY's target can be unroutable, on a real broker:

- E1, a well-formed event, is published to a private quorum origin queue
  whose message TTL expires it into the dead-letter queue, so its ``x-death``
  names the origin queue. The origin queue is then deleted, and E1 is
  replayed into it.
- E2, a well-formed event, is published straight to the dead-letter
  exchange, so it has no ``x-death`` and its origin queue decodes to ``""``.
  No queue is named ``""``, so its REPLAY routes nowhere either.

Both REPLAYs must report ORIGIN_QUEUE_DELETED, and both DLQ copies must
survive, back in the dead-letter queue once the session ends.

How the end state is read: a ready count does not include a delivery still
unsettled on an open channel, so the browse channel is closed before
anything is counted, and the broker then returns every delivery still
unsettled on it to the queue. That return is asynchronous to the close. A
held delivery is therefore taken with ``basic.get`` on the browse channel
before anything else reaches the queue and never settled; it comes back by
the same handling of the closed channel that returns any other delivery left
unsettled there, so the count is read once it is back. So the dead-letter
queue must end holding exactly E1, E2 and the held delivery, read on a
second channel and drained to check the bodies.

Counts are read with ``queue_counts``, never with a passive
``RobustChannel.declare_queue``, whose cached count is stale.

What is substituted: the connector's AMQP connection, pointed at this test's
live connection (``live_consume_loop``) so the browse loop's liveness poll
sees a live broker. The real browse loop is captured at import time, before
any fixture could replace it.

Every exchange and queue is uuid-named, so parallel workers cannot reach each
other's, and no shared-queue lock is needed.

No broker: ``OMNI_EVENTS_REQUIRE_LIVE_BROKER`` decides, via
``_connect_or_skip`` in this package's ``conftest.py`` -- set means a hard
failure, unset means a clean skip.
"""

import asyncio
import json
import uuid
from types import SimpleNamespace

import aio_pika
import pytest
import pytest_asyncio

from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter_actions import ReplayStatus
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from tests.integration_tests.rabbitmq.queue_counts import (
    READY_COUNT_POLL_INTERVAL_S,
    ready_count,
    wait_for_ready_count,
)
from tests.integration_tests.rabbitmq.test_dead_letter_capture import (
    _declare_dead_letter_topology,
    _delete_dead_letter_topology,
    _delete_queue,
    _origin_queue_args,
    _private_topology,
)

# Captured at import time, so calling it runs the REAL browse loop.
_REAL_BROWSE_WITH_CLIENT_ACKS = DeadLetterConsumer._browse_with_client_acks

#: E1: expired from the origin queue, so its x-death names that queue.
EXPIRED_EVENT_BODY = json.dumps(
    {"event_type": "test.unroutable-replay.expired"}
).encode()

#: E2: published straight to the dead-letter exchange, so it has no x-death.
DIRECT_EVENT_BODY = json.dumps({"event_type": "test.unroutable-replay.direct"}).encode()

#: Taken unsettled on the browse channel and returned when that channel
#: closes. Published straight to the dead-letter exchange, never browsed.
HELD_BODY = b"held unsettled on the browse channel"

#: The origin queue's message TTL: short, so E1 expires promptly.
ORIGIN_MESSAGE_TTL_MS = 200

#: E1 and E2, ready in the dead-letter queue before the browse.
DEAD_LETTERED = 2

#: E1, E2 and the held delivery, back in the dead-letter queue at the end.
LEFT_IN_THE_DLQ = 3

# How long to wait for the browse to yield, and for its cleanup. Generous
# against CI broker latency; only a failing test waits it out.
DELIVERY_TIMEOUT_S = 10.0

# How long to wait for a count the broker reaches on its own schedule rather
# than behind a confirm: E1 expiring into the dead-letter queue on
# the broker's TTL timer, and the deliveries returned to it after the browse
# channel closes. Wider than a confirmed publish's bound; only a failing test
# waits it out.
BROKER_TIMING_TIMEOUT_S = 30.0


async def _wait_for_ready_count_on_broker_time(
    channel, queue_name: str, expected: int
) -> int:
    """
    Read ``queue_name``'s ready count until it reaches ``expected`` or
    ``BROKER_TIMING_TIMEOUT_S`` passes, and return the last count read.

    ``wait_for_ready_count`` bounds its poll for a confirmed publish; this is
    the same poll with the wider bound a broker-timed change needs. The count
    is read on every wake before the deadline is checked, and the caller
    asserts the count returned, so a slow change fails as itself.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + BROKER_TIMING_TIMEOUT_S
    while True:
        count = await ready_count(channel, queue_name)
        if count >= expected or loop.time() >= deadline:
            return count
        await asyncio.sleep(READY_COUNT_POLL_INTERVAL_S)


async def _drain_bodies(queue) -> list[bytes]:
    """Take every ready message off ``queue`` and return the raw bodies."""
    bodies = []
    while (message := await queue.get(no_ack=True, fail=False)) is not None:
        bodies.append(message.body)
    return bodies


async def _replay(browse_channel, tracker, record):
    """REPLAY ``record`` to the origin queue the browse decoded for it."""
    return await DeadLetterConsumer.replay(
        browse_channel, tracker, record.delivery_tag, record.origin_queue
    )


async def _drive_episode(connection, topology, origin_name) -> SimpleNamespace:
    """
    Take the held delivery, dead-letter E1 and E2, browse them, delete E1's
    origin queue, REPLAY both, then read what the dead-letter queue is left
    holding once the browse channel is closed and the held delivery is back.

    :return: ``reached``, the dead-letter queue's ready count before the
        browse; ``records``, what the browse yielded; ``error``, what the
        browse or the REPLAYs raised, or None; ``replays``, the two REPLAY
        results, or None when the browse did not yield both; ``returned``,
        the dead-letter queue's ready count once the session is closed; and
        ``left``, the raw bodies the dead-letter queue held at the end.
    """
    # Publisher confirms (aio_pika's default, made explicit) and aio-pika's
    # default on_return_raises=False: the pool channel's settings, under
    # which an unroutable REPLAY resolves with the returned message.
    browse_channel = await connection.channel(publisher_confirms=True)
    generator = None
    records = []
    error = None
    replays = None
    try:
        dlx = await browse_channel.get_exchange(topology.dlx_name)
        # Passive, and not robust, as the service finds its own DLQ.
        dlq = await browse_channel.declare_queue(
            topology.dlq_name, passive=True, robust=False
        )

        await dlx.publish(
            aio_pika.Message(body=HELD_BODY), routing_key=topology.routing_key
        )
        held = await dlq.get(no_ack=False, timeout=DELIVERY_TIMEOUT_S)
        assert held.body == HELD_BODY, "the held delivery was not the one taken"

        await browse_channel.default_exchange.publish(
            aio_pika.Message(body=EXPIRED_EVENT_BODY), routing_key=origin_name
        )
        expired = await _wait_for_ready_count_on_broker_time(
            browse_channel, topology.dlq_name, 1
        )
        assert expired == 1, "the event did not expire into the DLQ"

        await dlx.publish(
            aio_pika.Message(body=DIRECT_EVENT_BODY), routing_key=topology.routing_key
        )
        reached = await wait_for_ready_count(
            browse_channel, topology.dlq_name, expected=DEAD_LETTERED
        )

        cleaned_up = asyncio.Event()

        async def _on_cleanup_complete():
            cleaned_up.set()

        tracker = AckTracker()
        generator = _REAL_BROWSE_WITH_CLIENT_ACKS(
            dlq, tracker, on_cleanup_complete=_on_cleanup_complete
        )

        # Kept rather than raised, so each test below reports its own
        # finding: what the REPLAYs reported, and what the queue was left
        # holding.
        try:
            async with asyncio.timeout(DELIVERY_TIMEOUT_S):
                while len(records) < DEAD_LETTERED:
                    records.append(await anext(generator))
            expired_record, direct_record = records
            await _delete_queue(connection, origin_name)
            replays = SimpleNamespace(
                into_deleted_origin=await _replay(
                    browse_channel, tracker, expired_record
                ),
                with_empty_origin=await _replay(browse_channel, tracker, direct_record),
            )
        except Exception as exc:  # noqa: BLE001 - the error is a finding
            error = exc

        await generator.aclose()
        generator = None
        async with asyncio.timeout(DELIVERY_TIMEOUT_S):
            await cleaned_up.wait()
    finally:
        if generator is not None:
            await generator.aclose()
        try:
            await browse_channel.close()
        except Exception:  # noqa: BLE001 - cleanup is best-effort
            pass

    count_channel = await connection.channel()
    try:
        returned = await _wait_for_ready_count_on_broker_time(
            count_channel, topology.dlq_name, expected=LEFT_IN_THE_DLQ
        )
        count_queue = await count_channel.get_queue(topology.dlq_name, ensure=False)
        left = await _drain_bodies(count_queue)
    finally:
        await count_channel.close()

    return SimpleNamespace(
        reached=reached,
        records=records,
        error=error,
        replays=replays,
        returned=returned,
        left=left,
    )


@pytest_asyncio.fixture
async def episode(live_consume_loop):
    topology = _private_topology()
    await _declare_dead_letter_topology(live_consume_loop, topology)
    origin_name = f"event-queue:test-unroutable-replay-{uuid.uuid4()}"
    try:
        channel = await live_consume_loop.channel()
        try:
            await channel.declare_queue(
                origin_name,
                durable=True,
                arguments=_origin_queue_args(
                    topology, **{"x-message-ttl": ORIGIN_MESSAGE_TTL_MS}
                ),
            )
        finally:
            await channel.close()
        result = await _drive_episode(live_consume_loop, topology, origin_name)
        result.origin_name = origin_name
        return result
    finally:
        await _delete_queue(live_consume_loop, origin_name)
        await _delete_dead_letter_topology(live_consume_loop, topology)


def _replays(episode):
    """
    The REPLAY results, failing with the episode's own error when the browse
    or the REPLAYs raised before both were taken.
    """
    assert (
        episode.replays is not None
    ), f"the browse or the REPLAYs raised: {episode.error!r}"
    return episode.replays


@pytest.mark.asyncio
class TestReplayingAnUnroutableDeadLetter:
    async def test_both_dead_letters_reach_the_dlq(self, episode):
        assert episode.reached == DEAD_LETTERED

    async def test_the_browse_and_the_replays_do_not_raise(self, episode):
        assert episode.error is None

    async def test_the_expired_dead_letter_names_its_origin_queue(self, episode):
        # The precondition for the deleted-origin REPLAY: it targets a queue
        # that really existed.
        assert episode.records[0].origin_queue == episode.origin_name

    async def test_the_direct_publish_has_an_empty_origin_queue(self, episode):
        assert episode.records[1].origin_queue == ""

    async def test_replay_into_a_deleted_origin_queue_is_origin_queue_deleted(
        self, episode
    ):
        result = _replays(episode).into_deleted_origin

        assert result.status is ReplayStatus.ORIGIN_QUEUE_DELETED

    async def test_replay_with_an_empty_origin_queue_is_origin_queue_deleted(
        self, episode
    ):
        result = _replays(episode).with_empty_origin

        assert result.status is ReplayStatus.ORIGIN_QUEUE_DELETED

    async def test_every_delivery_is_back_in_the_dlq_after_the_close(self, episode):
        # Read on broker time: a slow return fails here, as itself, before
        # the drain below counts what was left.
        assert episode.returned == LEFT_IN_THE_DLQ

    async def test_both_dlq_copies_survive(self, episode):
        # An unroutable REPLAY taken for a confirmed one would have acked the
        # DLQ copy: it would be missing here, and lost.
        assert sorted(episode.left) == sorted(
            [EXPIRED_EVENT_BODY, DIRECT_EVENT_BODY, HELD_BODY]
        )
