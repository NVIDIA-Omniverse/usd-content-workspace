# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REAL-broker test for a non-durable stream receiving a storage event that
names no resource address.

A spelling variant of a storage type (``OMNI.STORAGE.CREATED``) with a folder
``resource_id`` and no ``message`` is published through the real ``events``
topic exchange with the routing key ``routing.routing_key`` builds for it,
into a queue bound for the canonical ``omni.storage.created`` under that
folder. A marker event follows it. Both are consumed by the REAL non-durable
loop, ``_consume_with_delayed_acks``, with the REAL non-durable per-event
decision and the storage gate on.

The stream must deliver the marker without raising, and the unaddressed
event must not be left in the queue: it was refused and acked away, not
requeued. Were it requeued, every reconnect would receive it and end the
stream again.

What is substituted: the connector's AMQP connection, pointed at this test's
live connection (``live_consume_loop``) so the loop's liveness poll sees a
live broker, and the ack delay, made long so the marker's ack is still
pending when the stream closes.

The real consume loop is captured at import time, before the autouse
``mock_queue_iterator`` fixture in ``tests/integration_tests/conftest.py``
replaces the attribute, and so is the real non-durable decision, which the
autouse ``before_each`` fixture in ``tests/conftest.py`` replaces.

The queue is uuid-named and exclusive, and its bindings are on uuid-named
resources, so parallel workers cannot route into each other's queues.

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
from notification_common.rabbitmq import routing
from notification_common.storage.event_types import STORAGE_CREATED

from app.config import settings as _settings_module
from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from app.lib.permissions import permissions
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.integration_tests.rabbitmq.queue_counts import wait_for_ready_count
from tests.integration_tests.rabbitmq.test_update_durable_queue_bindings import (
    EVENTS_EXCHANGE,
)

# Captured at import time, before the autouse fixtures replace them. Calling
# these references runs the REAL consume loop and the REAL non-durable
# decision.
_REAL_CONSUME_WITH_DELAYED_ACKS = RabbitMQBase._consume_with_delayed_acks
_REAL_CAN_CONSUME_NON_DURABLE_QUEUE_EVENT = (
    permissions.can_consume_non_durable_queue_event
)

#: A spelling of ``STORAGE_CREATED`` that routing delivers to its bindings.
VARIANT_EVENT_TYPE = STORAGE_CREATED.upper()
MARKER_EVENT_TYPE = "test.unaddressed-storage.marker"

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


async def _publish(exchange, body: dict) -> None:
    await exchange.publish(
        aio_pika.Message(body=json.dumps(body).encode()),
        routing_key=routing.routing_key(body["event_type"], body["resource_id"]),
    )


async def _drain(queue) -> list[dict]:
    """Take every ready message off ``queue`` and return the parsed bodies."""
    bodies = []
    while (message := await queue.get(no_ack=True, fail=False)) is not None:
        bodies.append(json.loads(message.body))
    return bodies


async def _drive_episode(connection) -> SimpleNamespace:
    """
    Declare a fresh uuid-named exclusive queue bound on the real ``events``
    exchange for ``STORAGE_CREATED`` under a uuid folder and for the marker,
    publish the unaddressed variant and then the marker through the exchange,
    and consume the queue through the real non-durable loop until one event
    has been yielded. Then close the loop, wait for its cleanup, and take
    what the queue still holds. The queue and the channel are removed on
    every exit path.

    :return: ``reached``, the queue's ready message count after the variant
        alone was published; ``received``, the bodies the loop yielded;
        ``error``, what the loop raised instead of yielding, or None;
        ``left``, the bodies the queue held after cleanup; and the marker's
        body as ``marker_body``.
    """
    # Publisher confirms (aio_pika's default, made explicit): each publish
    # returns only once the broker has routed the message.
    channel = await connection.channel(publisher_confirms=True)
    queue = None
    generator = None
    try:
        exchange = await channel.declare_exchange(
            EVENTS_EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
        )
        queue_name = f"event-queue:test-unaddressed-storage-{uuid.uuid4()}"
        queue = await channel.declare_queue(queue_name, exclusive=True)

        folder = f"/{uuid.uuid4()}/"
        marker_resource = f"/{uuid.uuid4()}/marker.usd"
        groups = [
            FilterGroup(
                event_type=STORAGE_CREATED,
                filters=(
                    ResourceFilter(
                        filter_type=FilterType.STARTS_WITH_LAZY, resource_id=folder
                    ),
                ),
            ),
            FilterGroup(
                event_type=MARKER_EVENT_TYPE,
                filters=(
                    ResourceFilter(
                        filter_type=FilterType.EQ, resource_id=marker_resource
                    ),
                ),
            ),
        ]
        for key in binding_keys_from_filters(groups):
            await queue.bind(exchange, key)

        unaddressed_body = {
            "event_type": VARIANT_EVENT_TYPE,
            "resource_id": f"{folder}scene.usd",
        }
        await _publish(exchange, unaddressed_body)
        reached = await wait_for_ready_count(channel, queue.name, expected=1)

        # Published last on the same channel, so once the marker has been
        # yielded the unaddressed event before it has been decided.
        marker_body = {"event_type": MARKER_EVENT_TYPE, "resource_id": marker_resource}
        await _publish(exchange, marker_body)

        cleaned_up = asyncio.Event()

        async def _on_cleanup_complete():
            cleaned_up.set()

        generator = _REAL_CONSUME_WITH_DELAYED_ACKS(
            queue,
            _REAL_CAN_CONSUME_NON_DURABLE_QUEUE_EVENT,
            on_cleanup_complete=_on_cleanup_complete,
        )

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

        return SimpleNamespace(
            reached=reached,
            received=received,
            error=error,
            left=await _drain(queue),
            marker_body=marker_body,
        )
    finally:
        if generator is not None:
            await generator.aclose()
        if queue is not None:
            try:
                await queue.delete(if_unused=False, if_empty=False)
            except Exception:  # noqa: BLE001 - cleanup is best-effort
                pass
        try:
            await channel.close()
        except Exception:  # noqa: BLE001 - cleanup is best-effort
            pass


@pytest_asyncio.fixture
async def episode(live_consume_loop, storage_gate_on, long_ack_delay):
    return await _drive_episode(live_consume_loop)


@pytest.mark.asyncio
class TestAnUnaddressedStorageEventOverTheRealExchange:
    async def test_the_event_reaches_the_canonical_types_queue(self, episode):
        assert episode.reached == 1

    async def test_the_stream_does_not_raise(self, episode):
        assert episode.error is None

    async def test_the_marker_is_delivered(self, episode):
        assert episode.received == [episode.marker_body]

    async def test_the_unaddressed_event_is_not_left_in_the_queue(self, episode):
        # The marker is left: its ack was still delayed when the stream
        # closed, so the close nacked it back onto the queue.
        assert episode.left == [episode.marker_body]
