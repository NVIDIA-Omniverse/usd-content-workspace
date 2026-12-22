# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REAL-broker test for browsing dead letters whose body cannot be decoded.

A private dead-letter exchange and queue are declared with the service's own
dead-letter-queue arguments. Three messages reach the dead-letter queue, in
this order:

- U2, a JSON array, published to a private quorum origin queue whose message
  TTL expires it into the dead-letter queue, so it carries a real ``x-death``
  with reason ``expired`` and the origin queue's name;
- U1, a body that is not UTF-8, published straight to the dead-letter
  exchange, so it carries no ``x-death`` at all;
- a well-formed marker event, also published straight to the dead-letter
  exchange.

The REAL ``DeadLetterConsumer._browse_with_client_acks`` browses them. It must
yield all three, placeholders for U2 and U1 and the decoded marker behind
them, which proves the browse went on past both undecodable bodies. The
placeholders must carry the right size, problem, reason and origin queue.

Then the actions, through the REAL ``DeadLetterConsumer`` handlers:

- The origin queue is deleted and declared again without its TTL, so a
  republish that wrongly went through would stay there to be counted.
- REPLAY of U2 must be refused, and the origin queue must still be empty. The
  browse channel has publisher confirms, so a republish would have been
  confirmed before the REPLAY returned.
- DISCARD of U1, then DISCARD of U2 on the tag its REPLAY was refused for,
  must both be reported as discarded.

How the end state is read: a ready count does not include a delivery still
unsettled on an open channel, so the browse channel is closed before
anything is counted, and the broker then returns every delivery still
unsettled on it to the queue. That return is asynchronous to the close. A
held delivery is therefore taken with ``basic.get`` on the browse channel
before anything else reaches the queue and never settled; it comes back by
the same handling of the closed channel that returns any other delivery left
unsettled there, so the count is read once it is back, and a dead letter the
browse had stranded unsettled would be back beside it. The marker is not
settled by the test: the browse's cleanup nacks it back to the queue before
the close. So the dead-letter queue must end holding exactly the marker and
the held delivery, read on a second channel and drained to check the bodies.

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
from app.lib.rabbitmq.dead_letter_actions import ActionStatus, ReplayStatus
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

MARKER_EVENT_TYPE = "test.undecodable-dead-letter.marker"

#: U1: not UTF-8, published straight to the dead-letter exchange.
NOT_UTF8_BODY = b"\xff\xfe this dead letter is not utf-8"

#: U2: JSON whose top level is not an object, expired from an origin queue.
NOT_AN_OBJECT_BODY = b'["this dead letter is not an object"]'

#: Taken unsettled on the browse channel and returned when that channel
#: closes. Published straight to the dead-letter exchange, never browsed.
HELD_BODY = b"held unsettled on the browse channel"

#: The origin queue's message TTL: short, so U2 expires promptly.
ORIGIN_MESSAGE_TTL_MS = 200

#: U2, U1 and the marker, ready in the dead-letter queue before the browse.
DEAD_LETTERED = 3

#: The marker and the held delivery, back in the dead-letter queue at the end.
LEFT_IN_THE_DLQ = 2

# How long to wait for the browse to yield, and for its cleanup. Generous
# against CI broker latency; only a failing test waits it out.
DELIVERY_TIMEOUT_S = 10.0

# How long to wait for a count the broker reaches on its own schedule rather
# than behind a confirm: U2 expiring into the dead-letter queue on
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


async def _declare_origin_queue(connection, topology, origin_name, **extra):
    """Declare the private quorum origin queue on its own channel."""
    channel = await connection.channel()
    try:
        await channel.declare_queue(
            origin_name, durable=True, arguments=_origin_queue_args(topology, **extra)
        )
    finally:
        await channel.close()


async def _drain_bodies(queue) -> list[bytes]:
    """Take every ready message off ``queue`` and return the raw bodies."""
    bodies = []
    while (message := await queue.get(no_ack=True, fail=False)) is not None:
        bodies.append(message.body)
    return bodies


def _record_with_problem(records, problem):
    """The browsed record whose ``undecodable_problem`` is ``problem``."""
    return next(r for r in records if r.undecodable_problem == problem)


async def _act(connection, topology, origin_name, browse_channel, tracker, records):
    """
    REPLAY U2, then DISCARD U1 and U2, and return what each reported plus
    the origin queue's ready count straight after the REPLAY.
    """
    not_utf8 = _record_with_problem(records, "PROBLEM_NOT_UTF8")
    not_an_object = _record_with_problem(records, "PROBLEM_NOT_AN_OBJECT")

    # Without the TTL, a republish that wrongly went through would stay in
    # the origin queue rather than expire straight back into the DLQ.
    await _delete_queue(connection, origin_name)
    await _declare_origin_queue(connection, topology, origin_name)

    replay = await DeadLetterConsumer.replay(
        browse_channel,
        tracker,
        not_an_object.delivery_tag,
        not_an_object.origin_queue,
    )
    origin_ready_after_replay = await ready_count(browse_channel, origin_name)
    discard_not_utf8 = await DeadLetterConsumer.discard(tracker, not_utf8.delivery_tag)
    discard_not_an_object = await DeadLetterConsumer.discard(
        tracker, not_an_object.delivery_tag
    )
    return SimpleNamespace(
        replay=replay,
        origin_ready_after_replay=origin_ready_after_replay,
        discard_not_utf8=discard_not_utf8,
        discard_not_an_object=discard_not_an_object,
    )


async def _drive_episode(connection, topology, origin_name) -> SimpleNamespace:
    """
    Take the held delivery, dead-letter U2, U1 and the marker, browse them,
    act on the placeholders, then read what the dead-letter queue is left
    holding once the browse channel is closed and the held delivery is back.

    :return: ``reached``, the dead-letter queue's ready count before the
        browse; ``records``, what the browse yielded; ``error``, what the
        browse or the actions raised, or None; ``actions``, what the actions
        reported, or None when the browse did not yield all three;
        ``returned``, the dead-letter queue's ready count once the session is
        closed; and ``left``, the raw bodies the dead-letter queue held at the
        end.
    """
    # Publisher confirms (aio_pika's default, made explicit): each publish
    # returns only once the broker has routed the message, and the REPLAY
    # republishes on this same channel.
    browse_channel = await connection.channel(publisher_confirms=True)
    generator = None
    records = []
    error = None
    actions = None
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
            aio_pika.Message(body=NOT_AN_OBJECT_BODY), routing_key=origin_name
        )
        expired = await _wait_for_ready_count_on_broker_time(
            browse_channel, topology.dlq_name, 1
        )
        assert expired == 1, "the non-object body did not expire into the DLQ"

        await dlx.publish(
            aio_pika.Message(body=NOT_UTF8_BODY), routing_key=topology.routing_key
        )
        # Published last, so once it is yielded both undecodable dead letters
        # ahead of it have been read.
        marker_body = json.dumps({"event_type": MARKER_EVENT_TYPE}).encode()
        await dlx.publish(
            aio_pika.Message(body=marker_body), routing_key=topology.routing_key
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
        # finding: what the browse did, and what the queue was left holding.
        try:
            async with asyncio.timeout(DELIVERY_TIMEOUT_S):
                while len(records) < DEAD_LETTERED:
                    records.append(await anext(generator))
            actions = await _act(
                connection, topology, origin_name, browse_channel, tracker, records
            )
        except Exception as exc:  # noqa: BLE001 - the browse's error is a finding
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
        actions=actions,
        returned=returned,
        left=left,
        marker_body=marker_body,
    )


@pytest_asyncio.fixture
async def episode(live_consume_loop):
    topology = _private_topology()
    await _declare_dead_letter_topology(live_consume_loop, topology)
    origin_name = f"event-queue:test-undecodable-dead-letter-{uuid.uuid4()}"
    try:
        await _declare_origin_queue(
            live_consume_loop,
            topology,
            origin_name,
            **{"x-message-ttl": ORIGIN_MESSAGE_TTL_MS},
        )
        result = await _drive_episode(live_consume_loop, topology, origin_name)
        result.origin_name = origin_name
        return result
    finally:
        await _delete_queue(live_consume_loop, origin_name)
        await _delete_dead_letter_topology(live_consume_loop, topology)


def _placeholder(episode, problem):
    return _record_with_problem(episode.records, problem)


@pytest.mark.asyncio
class TestBrowsingUndecodableDeadLetters:
    async def test_all_three_dead_letters_reach_the_dlq(self, episode):
        assert episode.reached == DEAD_LETTERED

    async def test_the_browse_does_not_raise(self, episode):
        assert episode.error is None

    async def test_the_browse_reaches_the_marker_past_both_placeholders(self, episode):
        problems = [record.undecodable_problem for record in episode.records]

        assert problems == ["PROBLEM_NOT_AN_OBJECT", "PROBLEM_NOT_UTF8", None]

    async def test_the_marker_decodes(self, episode):
        assert episode.records[-1].event_type == MARKER_EVENT_TYPE

    async def test_the_direct_publish_reports_its_size(self, episode):
        placeholder = _placeholder(episode, "PROBLEM_NOT_UTF8")

        assert placeholder.body_size_bytes == len(NOT_UTF8_BODY)

    async def test_the_direct_publish_has_an_unspecified_reason(self, episode):
        placeholder = _placeholder(episode, "PROBLEM_NOT_UTF8")

        assert placeholder.reason == "REASON_UNSPECIFIED"

    async def test_the_direct_publish_has_an_empty_origin_queue(self, episode):
        placeholder = _placeholder(episode, "PROBLEM_NOT_UTF8")

        assert placeholder.origin_queue == ""

    async def test_the_expired_body_reports_its_size(self, episode):
        placeholder = _placeholder(episode, "PROBLEM_NOT_AN_OBJECT")

        assert placeholder.body_size_bytes == len(NOT_AN_OBJECT_BODY)

    async def test_the_expired_body_has_the_expired_reason(self, episode):
        placeholder = _placeholder(episode, "PROBLEM_NOT_AN_OBJECT")

        assert placeholder.reason == "REASON_EXPIRED"

    async def test_the_expired_body_names_its_origin_queue(self, episode):
        placeholder = _placeholder(episode, "PROBLEM_NOT_AN_OBJECT")

        assert placeholder.origin_queue == episode.origin_name


def _actions(episode):
    """
    What the actions reported, failing with the episode's own error when the
    browse or the actions raised before any were taken.
    """
    assert (
        episode.actions is not None
    ), f"the browse or actions raised: {episode.error!r}"
    return episode.actions


@pytest.mark.asyncio
class TestActingOnUndecodableDeadLetters:
    async def test_replay_is_refused(self, episode):
        assert _actions(episode).replay.status is ReplayStatus.REPLAY_REFUSED

    async def test_a_refused_replay_publishes_nothing_to_the_origin_queue(
        self, episode
    ):
        assert _actions(episode).origin_ready_after_replay == 0

    async def test_the_direct_publish_is_discarded(self, episode):
        assert _actions(episode).discard_not_utf8.status is ActionStatus.DISCARDED

    async def test_the_refused_dead_letter_is_discarded_on_the_same_tag(self, episode):
        assert _actions(episode).discard_not_an_object.status is ActionStatus.DISCARDED

    async def test_every_delivery_is_back_in_the_dlq_after_the_close(self, episode):
        # Read on broker time: a slow return fails here, as itself, before
        # the drain below counts what was left.
        assert episode.returned == LEFT_IN_THE_DLQ

    async def test_the_dlq_ends_with_only_the_marker_and_the_held_delivery(
        self, episode
    ):
        # Neither discarded dead letter is back, and nothing the browse read
        # was left stranded unsettled: it would have returned on the close.
        assert sorted(episode.left) == sorted([episode.marker_body, HELD_BODY])
