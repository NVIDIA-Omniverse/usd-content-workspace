# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REAL-broker test for a delivery whose body is not a UTF-8 JSON object.

A body that is not JSON is published through the real ``events`` topic
exchange into a queue bound for a marker event, and the marker follows it.
Both are consumed by a REAL consume loop with a REAL per-event decision, once
for each queue kind:

- a classic exclusive queue, the non-durable shape, through
  ``_consume_with_delayed_acks`` with the non-durable decision;
- a uuid-named quorum queue with a private dead-letter exchange and queue,
  the durable shape, through ``_consume_with_client_acks`` with the durable
  decision.

The stream must deliver the marker without raising, and the unparseable
delivery must leave the queue for good: settled once by an ack, neither left
unsettled, requeued nor dead-lettered.

How an unsettled delivery is told apart: a ready count does not include a
delivery that is still unsettled on an open channel, so the consume channel
is closed before anything is counted, and the broker then returns every
delivery still unsettled on it to the queue. That return is asynchronous to
the close, so a count read straight after the close could miss it. A second
delivery, the held one, is taken with ``basic.get`` on the consume channel
before the stream starts and never settled. The broker returns it by the
same handling of the closed channel that returns any other delivery left
unsettled there, so the count is read once the held delivery is back, and
an unsettled unparseable delivery would be back beside it. The marker is
not settled by the test either: the loop's cleanup hands it back to the
queue before the close. So the queue must end holding exactly the marker and
the held delivery, read on a second channel.

For the quorum queue, the private dead-letter queue must also be empty: a
reject without requeue would have dead-lettered the unparseable delivery
there before the marker was yielded.

What is substituted: the connector's AMQP connection, pointed at this test's
live connection (``live_consume_loop``) so the loop's liveness poll sees a
live broker; the ack delay, made long so the delayed-ack loop's marker ack is
still pending when the stream closes; and the permission switch, turned off
so the durable decision allows the marker without a permission service.

The real consume loops are captured at import time, before the autouse
``mock_queue_iterator`` fixture in ``tests/integration_tests/conftest.py``
replaces the attributes, and so are the real per-event decisions, which the
autouse ``before_each`` fixture in ``tests/conftest.py`` replaces.

Every queue and exchange is uuid-named, the classic queue is exclusive, and
the binding is on a uuid-named resource, so parallel workers cannot route
into each other's queues.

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
from notification_common.config.common_settings import common_settings
from notification_common.rabbitmq import routing

from app.config import settings as _settings_module
from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from app.lib.permissions import permissions
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.integration_tests.rabbitmq.queue_counts import (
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
from tests.integration_tests.rabbitmq.test_update_durable_queue_bindings import (
    EVENTS_EXCHANGE,
)

# Captured at import time, before the autouse fixtures replace them. Calling
# these references runs the REAL consume loops and the REAL decisions.
_REAL_CONSUME_WITH_DELAYED_ACKS = RabbitMQBase._consume_with_delayed_acks
_REAL_CONSUME_WITH_CLIENT_ACKS = RabbitMQBase._consume_with_client_acks
_REAL_CAN_CONSUME_NON_DURABLE_QUEUE_EVENT = (
    permissions.can_consume_non_durable_queue_event
)
_REAL_CAN_CONSUME_DURABLE_QUEUE_EVENT = permissions.can_consume_durable_queue_event

MARKER_EVENT_TYPE = "test.unparseable-body.marker"

#: Not JSON, so the consume loop's parse guard skip-acks it.
UNPARSEABLE_BODY = b"this delivery body is not json"

#: Taken unsettled on the consume channel and returned to the queue when that
#: channel closes. Published straight to the queue, never through a loop.
HELD_BODY = b"held unsettled on the consume channel"

#: The unparseable delivery and the marker, both published through the
#: exchange while the held delivery is out.
PUBLISHED_THROUGH_THE_EXCHANGE = 2

#: The marker and the held delivery, back in the queue at the end.
LEFT_IN_THE_QUEUE = 2

# How long to wait for the marker, and for the loop's cleanup. Generous
# against CI broker latency; only a failing test waits it out.
DELIVERY_TIMEOUT_S = 10.0

# Longer than any test, so the marker's delayed ack is still pending at close.
LONG_ACK_DELAY_S = 999.0


@pytest.fixture
def long_ack_delay(mocker):
    mocker.patch.object(
        _settings_module.settings, "server_ack_delay_seconds", LONG_ACK_DELAY_S
    )


@pytest.fixture
def permissions_off(mocker):
    mocker.patch.object(common_settings, "permissions_enabled", False)


async def _drain_bodies(queue) -> list[bytes]:
    """Take every ready message off ``queue`` and return the raw bodies."""
    bodies = []
    while (message := await queue.get(no_ack=True, fail=False)) is not None:
        bodies.append(message.body)
    return bodies


async def _drive_episode(connection, declare_queue, start_loop) -> SimpleNamespace:
    """
    Take the held delivery, run one stream over an unparseable delivery and
    a marker, then read what the queue is left holding once the consume
    channel is closed and the held delivery is back.

    :param declare_queue: An ``async (channel)`` callable declaring the
        queue on the consume channel and returning it.
    :param start_loop: A ``(queue, on_cleanup_complete)`` callable returning
        the real consume loop's generator.
    :return: ``reached``, the queue's ready count once the unparseable body
        and the marker were published; ``received``, the bodies the loop
        yielded; ``error``, what the loop raised instead of yielding, or
        None; ``left``, the raw bodies the queue held after the consume
        channel closed; and the marker's body as ``marker_body``.
    """
    # Publisher confirms (aio_pika's default, made explicit): each publish
    # returns only once the broker has routed the message.
    consume_channel = await connection.channel(publisher_confirms=True)
    generator = None
    try:
        queue = await declare_queue(consume_channel)
        exchange = await consume_channel.declare_exchange(
            EVENTS_EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
        )
        marker_resource = f"/{uuid.uuid4()}/marker.usd"
        groups = [
            FilterGroup(
                event_type=MARKER_EVENT_TYPE,
                filters=(
                    ResourceFilter(
                        filter_type=FilterType.EQ, resource_id=marker_resource
                    ),
                ),
            )
        ]
        for key in binding_keys_from_filters(groups):
            await queue.bind(exchange, key)

        await consume_channel.default_exchange.publish(
            aio_pika.Message(body=HELD_BODY), routing_key=queue.name
        )
        held = await queue.get(no_ack=False, timeout=DELIVERY_TIMEOUT_S)
        assert held.body == HELD_BODY, "the held delivery was not the one taken"

        routing_key = routing.routing_key(MARKER_EVENT_TYPE, marker_resource)
        await exchange.publish(
            aio_pika.Message(body=UNPARSEABLE_BODY), routing_key=routing_key
        )
        # Published last on the same channel, so once the marker has been
        # yielded the unparseable delivery before it has been decided.
        marker_body = {"event_type": MARKER_EVENT_TYPE, "resource_id": marker_resource}
        await exchange.publish(
            aio_pika.Message(body=json.dumps(marker_body).encode()),
            routing_key=routing_key,
        )
        reached = await wait_for_ready_count(
            consume_channel, queue.name, expected=PUBLISHED_THROUGH_THE_EXCHANGE
        )

        cleaned_up = asyncio.Event()

        async def _on_cleanup_complete():
            cleaned_up.set()

        generator = start_loop(queue, _on_cleanup_complete)

        received = []
        error = None
        # Kept rather than raised, so each test below reports its own
        # finding: what the stream did, and what the queue was left holding.
        try:
            async with asyncio.timeout(DELIVERY_TIMEOUT_S):
                received.append((await anext(generator)).message)
        except Exception as exc:  # noqa: BLE001 - the stream's error is a finding
            error = exc

        await generator.aclose()
        generator = None
        async with asyncio.timeout(DELIVERY_TIMEOUT_S):
            await cleaned_up.wait()
    finally:
        if generator is not None:
            await generator.aclose()
        try:
            await consume_channel.close()
        except Exception:  # noqa: BLE001 - cleanup is best-effort
            pass

    count_channel = await connection.channel()
    try:
        await wait_for_ready_count(
            count_channel, queue.name, expected=LEFT_IN_THE_QUEUE
        )
        count_queue = await count_channel.get_queue(queue.name, ensure=False)
        left = await _drain_bodies(count_queue)
    finally:
        await count_channel.close()

    return SimpleNamespace(
        reached=reached,
        received=received,
        error=error,
        left=left,
        marker_body=marker_body,
    )


def _expected_left(episode) -> list[bytes]:
    return sorted([json.dumps(episode.marker_body).encode(), HELD_BODY])


@pytest_asyncio.fixture
async def classic_episode(live_consume_loop, long_ack_delay):
    """The non-durable shape: a classic exclusive queue, delayed acks."""
    queue_name = f"event-queue:test-unparseable-body-{uuid.uuid4()}"

    async def _declare(channel):
        return await channel.declare_queue(queue_name, exclusive=True)

    def _start(queue, on_cleanup_complete):
        return _REAL_CONSUME_WITH_DELAYED_ACKS(
            queue,
            _REAL_CAN_CONSUME_NON_DURABLE_QUEUE_EVENT,
            on_cleanup_complete=on_cleanup_complete,
        )

    try:
        return await _drive_episode(live_consume_loop, _declare, _start)
    finally:
        await _delete_queue(live_consume_loop, queue_name)


@pytest.mark.asyncio
class TestAnUnparseableBodyOnAClassicQueue:
    async def test_the_unparseable_body_reaches_the_queue(self, classic_episode):
        assert classic_episode.reached == PUBLISHED_THROUGH_THE_EXCHANGE

    async def test_the_stream_does_not_raise(self, classic_episode):
        assert classic_episode.error is None

    async def test_the_marker_is_delivered(self, classic_episode):
        assert classic_episode.received == [classic_episode.marker_body]

    async def test_the_unparseable_delivery_is_not_back_in_the_queue(
        self, classic_episode
    ):
        assert sorted(classic_episode.left) == _expected_left(classic_episode)


@pytest_asyncio.fixture
async def quorum_episode(live_consume_loop, permissions_off):
    """
    The durable shape: a quorum queue dead-lettering to a private exchange
    and queue, client acks. The dead-letter queue's ready count is read on
    its own channel once the episode is over.
    """
    topology = _private_topology()
    await _declare_dead_letter_topology(live_consume_loop, topology)
    queue_name = f"event-queue:test-unparseable-body-{uuid.uuid4()}"

    async def _declare(channel):
        return await channel.declare_queue(
            queue_name, durable=True, arguments=_origin_queue_args(topology)
        )

    def _start(queue, on_cleanup_complete):
        return _REAL_CONSUME_WITH_CLIENT_ACKS(
            queue,
            _REAL_CAN_CONSUME_DURABLE_QUEUE_EVENT,
            AckTracker(),
            on_cleanup_complete=on_cleanup_complete,
        )

    try:
        episode = await _drive_episode(live_consume_loop, _declare, _start)
        channel = await live_consume_loop.channel()
        try:
            episode.dead_lettered = await ready_count(channel, topology.dlq_name)
        finally:
            await channel.close()
        return episode
    finally:
        await _delete_queue(live_consume_loop, queue_name)
        await _delete_dead_letter_topology(live_consume_loop, topology)


@pytest.mark.asyncio
class TestAnUnparseableBodyOnAQuorumQueue:
    async def test_the_unparseable_body_reaches_the_queue(self, quorum_episode):
        assert quorum_episode.reached == PUBLISHED_THROUGH_THE_EXCHANGE

    async def test_the_stream_does_not_raise(self, quorum_episode):
        assert quorum_episode.error is None

    async def test_the_marker_is_delivered(self, quorum_episode):
        assert quorum_episode.received == [quorum_episode.marker_body]

    async def test_the_unparseable_delivery_is_not_back_in_the_queue(
        self, quorum_episode
    ):
        assert sorted(quorum_episode.left) == _expected_left(quorum_episode)

    async def test_the_unparseable_delivery_is_not_dead_lettered(self, quorum_episode):
        assert quorum_episode.dead_lettered == 0
