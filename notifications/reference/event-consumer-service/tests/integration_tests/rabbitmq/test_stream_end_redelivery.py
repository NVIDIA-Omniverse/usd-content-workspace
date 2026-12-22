# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REAL-broker integration test: a delivery a client still holds when its
durable consume-with-acks stream ends spends the queue's delivery limit.

One live episode drives the chain, end to end (one per xdist worker; see the
fixture's caveat), and every assertion below reads a field off it:

  the REAL ``_consume_with_client_acks`` hands the probe to its client, which
  neither acks nor nacks it
    -> the stream ends (the generator is closed, as on a client disconnect)
    -> the REAL cleanup cancels the consumer and returns the held delivery
       with ``basic.reject(requeue=True)`` on a REAL quorum queue
    -> a fresh stream on the same queue receives it again, and so on
    -> each stream end raises the message's delivery count, until it passes
       the queue's delivery limit
    -> the broker dead-letters it into this episode's DLQ with reason
       ``delivery_limit``.

The return is what discriminates: RabbitMQ 4.3 and later count a reject
with requeue toward a quorum queue's delivery limit but not a
``basic.nack(requeue=True)``, so on such a broker a cleanup that nacked its
held deliveries would have the message redelivered forever. The assertions
hold on every broker version the integration job runs.

Scope/isolation notes:

- The real ``_consume_with_client_acks`` is captured at import time, before
  the autouse ``mock_queue_iterator`` replaces the attribute, and all broker
  traffic runs on the ``module_live_broker_connection`` fixture.
- The origin queue is ``uuid``-named, the probe carries a ``uuid``
  correlation id, and the dead-letter topology is a ``uuid``-named DLX/DLQ
  pair of this episode's own, so the module is safe under ``pytest -n auto``.
  Teardown deletes the queue and the topology.
- Each stream's cleanup runs in a detached task; the episode waits for it
  through ``on_cleanup_complete`` before it opens the next stream, so the
  return has reached the broker by then.
- ``OMNI_EVENTS_REQUIRE_LIVE_BROKER`` governs the no-broker case, via
  ``_connect_or_skip`` in this package's ``conftest.py``.
"""

import asyncio
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio

from app.config import settings
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.integration_tests.rabbitmq.test_client_nack_redelivery import (
    DELIVERY_LIMIT,
    MAX_DELIVERY_ATTEMPTS,
    TEST_POLL_SECONDS,
    _best_effort_delete_queue,
    _next_delivery,
    _publish_probe,
)
from tests.integration_tests.rabbitmq.test_dead_letter_capture import (
    _declare_dead_letter_topology,
    _delete_dead_letter_topology,
    _drain_dlq_for,
    _origin_queue_args,
    _private_topology,
    _x_death_for_origin,
)

# Captured at import time, before the autouse ``mock_queue_iterator`` fixture
# in ``tests/integration_tests/conftest.py`` replaces the attribute with a
# canned generator. Calling this reference runs the REAL consume loop.
_REAL_CONSUME_WITH_CLIENT_ACKS = RabbitMQBase._consume_with_client_acks

_ORIGIN_QUEUE_PREFIX = "test-stream-end-origin"

# A hang guard on each stream's cleanup, which is one cancel and one return
# against a local broker. Far above any CI stall, so it only turns a cleanup
# that never finishes into a named failure.
CLEANUP_TIMEOUT_S = 30.0


async def _hold_one_delivery_then_end_the_stream(queue):
    """
    Open a stream, take one delivery without settling it, then end the stream
    and wait for its cleanup.

    :returns: ``(delivery, x_delivery_count, cleaned_up)``: the event, or
        ``None`` when none arrived; the broker's ``x-delivery-count`` on it,
        with the absent header of a first delivery read as 0; and whether the
        stream's cleanup reported completion.
    """
    cleanup_done = asyncio.Event()

    async def _on_cleanup_complete():
        cleanup_done.set()

    async def _authz(_message):
        return True

    ack_tracker = AckTracker()
    generator = _REAL_CONSUME_WITH_CLIENT_ACKS(
        queue, _authz, ack_tracker, on_cleanup_complete=_on_cleanup_complete
    )
    delivery = None
    count = None
    try:
        delivery = await _next_delivery(generator)
        if delivery is not None:
            # Read while the delivery is still tracked; the cleanup pops it.
            headers = ack_tracker.get(delivery.delivery_tag).headers or {}
            count = headers.get("x-delivery-count") or 0
    finally:
        await generator.aclose()
    try:
        await asyncio.wait_for(cleanup_done.wait(), timeout=CLEANUP_TIMEOUT_S)
    except asyncio.TimeoutError:
        pass
    return delivery, count, cleanup_done.is_set()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def stream_end_episode(module_live_broker_connection, module_mocker):
    """
    Drive one message through repeated stream ends against the live broker
    and record what happened.

    Steps:

    1. Declare a uuid-named DLX/DLQ pair and a uuid-named quorum origin queue
       pointed at it, with a low ``x-delivery-limit``.
    2. Publish one correlation-id-tagged probe message.
    3. Loop: open a REAL client-ack stream, take the delivery without settling
       it, close the stream and wait for its cleanup, until a stream receives
       nothing (the broker dead-lettered the message) or the attempt ceiling
       is reached.
    4. Poll this episode's own DLQ for the correlation id.

    Records rather than asserts, so the live drive runs once and each test
    below reads one field of it.

    CAVEAT, as for the episode in ``test_client_nack_redelivery.py``:
    ``pytest.ini`` sets ``addopts = -n auto`` and xdist's default
    ``--dist load`` hands out tests individually, so under the repo default
    each worker that runs one of these tests builds its own copy of this
    episode, each ending on one ``DELIVERY_TIMEOUT_S`` wait for a delivery
    that never arrives. Module scope saves the repeat drives only under
    ``-n0`` or ``--dist loadscope``. The copies stay isolated from each other
    because each declares its own uuid-named queue and topology.
    """
    connection = module_live_broker_connection

    module_mocker.patch.object(
        settings.settings, "consumer_liveness_poll_seconds", TEST_POLL_SECONDS
    )
    module_mocker.patch.object(RabbitMQBase.connector, "_connection", connection)
    module_mocker.patch.object(RabbitMQBase.connector, "closing", False)

    topology = _private_topology()
    await _declare_dead_letter_topology(connection, topology)

    queue_name = f"{_ORIGIN_QUEUE_PREFIX}-{uuid.uuid4()}"
    correlation_id = str(uuid.uuid4())

    consume_channel = None
    try:
        consume_channel = await connection.channel()
        queue = await consume_channel.declare_queue(
            queue_name,
            durable=True,
            robust=False,
            arguments=_origin_queue_args(
                topology, **{"x-delivery-limit": DELIVERY_LIMIT}
            ),
        )

        await _publish_probe(connection, queue_name, correlation_id)

        deliveries = []
        delivery_counts = []
        cleanups = []
        for _ in range(MAX_DELIVERY_ATTEMPTS):
            delivery, count, cleaned_up = await _hold_one_delivery_then_end_the_stream(
                queue
            )
            cleanups.append(cleaned_up)
            if delivery is None:
                break
            deliveries.append(delivery)
            delivery_counts.append(count)

        dead_letter = await _drain_dlq_for(connection, topology, correlation_id)

        yield SimpleNamespace(
            queue_name=queue_name,
            dlq_name=topology.dlq_name,
            deliveries=deliveries,
            delivery_counts=delivery_counts,
            cleanups=cleanups,
            dead_letter=dead_letter,
            x_death=(
                None
                if dead_letter is None
                else _x_death_for_origin(dead_letter, queue_name)
            ),
        )
    finally:
        await _best_effort_delete_queue(connection, queue_name)
        await _delete_dead_letter_topology(connection, topology)
        if consume_channel is not None:
            try:
                await consume_channel.close()
            except Exception:  # noqa: BLE001 - cleanup is best-effort
                pass


class TestAHeldDeliveryAtStreamEndDeadLetters:
    """
    Each stream end returns the delivery its client held as a failed one, so
    a client that keeps disconnecting on a message eventually dead-letters it
    rather than looping on it forever.
    """

    @pytest.mark.asyncio
    async def test_every_streams_cleanup_completed(self, stream_end_episode):
        # The non-vacuity control: each stream's return is only known to have
        # reached the broker once its cleanup reported completion.
        assert stream_end_episode.cleanups and all(stream_end_episode.cleanups), (
            "a stream's cleanup did not report completion within "
            f"{CLEANUP_TIMEOUT_S}s: {stream_end_episode.cleanups}"
        )

    @pytest.mark.asyncio
    async def test_a_held_message_comes_back_after_its_stream_ends(
        self, stream_end_episode
    ):
        assert len(stream_end_episode.deliveries) > 1, (
            "a message held when its stream ended was never redelivered; the "
            f"broker only handed it over {len(stream_end_episode.deliveries)} "
            "time(s)"
        )

    @pytest.mark.asyncio
    async def test_the_broker_stopped_redelivering(self, stream_end_episode):
        # Hitting the attempt ceiling would mean the message was still being
        # redelivered, i.e. the delivery limit never bit.
        assert len(stream_end_episode.deliveries) < MAX_DELIVERY_ATTEMPTS, (
            "the message was still being redelivered after "
            f"{MAX_DELIVERY_ATTEMPTS} stream ends; the delivery limit of "
            f"{DELIVERY_LIMIT} never took effect"
        )

    @pytest.mark.asyncio
    async def test_the_message_lands_in_the_dead_letter_queue(self, stream_end_episode):
        assert stream_end_episode.dead_letter is not None, (
            "a message held past the queue's delivery limit did not appear in "
            f"the DLQ {stream_end_episode.dlq_name!r}"
        )

    @pytest.mark.asyncio
    async def test_the_dead_letter_reason_is_delivery_limit(self, stream_end_episode):
        assert stream_end_episode.x_death["reason"] == "delivery_limit"

    @pytest.mark.asyncio
    async def test_every_stream_end_advanced_the_delivery_count(
        self, stream_end_episode
    ):
        # The broker's x-delivery-count on each successive delivery of the
        # SAME message strictly increases, so stream ends accumulate toward
        # the limit rather than resetting it.
        counts = stream_end_episode.delivery_counts

        assert counts == sorted(set(counts)), (
            "the broker's x-delivery-count did not strictly increase across "
            f"redeliveries of the same message: {counts}"
        )

    @pytest.mark.asyncio
    async def test_the_last_delivery_reached_the_queues_limit(self, stream_end_episode):
        # The final delivery already carried a count at the limit, so the
        # stream end that followed pushed it over.
        assert stream_end_episode.delivery_counts[-1] == DELIVERY_LIMIT
