# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REAL-broker tests for ``RabbitMQBase._update_bindings``.

The unit tests in
``tests/app/lib/rabbitmq/rabbitmq_base/test_update_bindings.py`` pin which
keys an update binds and unbinds. These check the end state where it actually
lives: after an update, the broker routes an event published with the
publisher's own encoding (``routing.routing_key``) to the queue exactly when a
filter in the new set covers it, including a filter the client regrouped
rather than changed. With the method put back to its earlier per-group set
difference, the three tests that publish to the kept folder failed against a
RabbitMQ 4.0.5 broker (the kept folder's binding was gone); the added-folder
test passed under both.

Each test builds a uuid-named topic exchange and exclusive queue of its own,
points ``RabbitMQBase.connector.get_exchange`` at that exchange, binds the
current set's keys as queue creation would, and runs the real
``_update_bindings``. Teardown deletes both. The autouse broker fakes from the
parent conftests are not in the path: the connection comes from
``live_broker_connection``, opened with the real ``connect_robust``, and
``OMNI_EVENTS_REQUIRE_LIVE_BROKER`` decides whether a missing broker skips or
fails (see this package's ``conftest.py``).
"""

import asyncio
import uuid

import aio_pika
import pytest
import pytest_asyncio
from notification_common.rabbitmq import routing
from notification_common.storage.event_types import STORAGE_CREATED

from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase

_FOLDER_A = "/a/"
_FOLDER_B = "/b/"

# One file directly inside each folder, so a STARTS_WITH_LAZY filter on the
# folder covers it.
_EVENT_IN_A = "/a/scene.usd"
_EVENT_IN_B = "/b/scene.usd"

# How long to wait for the last published event to come back. Generous
# against CI broker latency; only a failing test waits it out.
DELIVERY_TIMEOUT_S = 10.0


def _storage_group(*folders: str) -> FilterGroup:
    """
    One STORAGE_CREATED group watching ``folders`` with lazy filters: the
    group-per-event-type shape a client adds a folder to by resending the
    group with the folder appended.
    """
    filters = tuple(
        ResourceFilter(filter_type=FilterType.STARTS_WITH_LAZY, resource_id=folder)
        for folder in folders
    )
    return FilterGroup(event_type=STORAGE_CREATED, filters=filters)


async def _delete_topology(connection, name):
    """
    Delete the test's exchange and queue on a fresh channel, best-effort.

    The exchange goes first because nothing else removes it; the queue is
    exclusive, so the broker also drops it when the connection closes.
    """
    channel = await connection.channel()
    try:
        await channel.exchange_delete(name)
        await channel.queue_delete(name)
    except Exception:  # noqa: BLE001 - cleanup is best-effort
        pass
    finally:
        try:
            await channel.close()
        except Exception:  # noqa: BLE001 - cleanup is best-effort
            pass


@pytest_asyncio.fixture
async def topology(live_broker_connection, mocker):
    """
    A private topic exchange and queue, with the connector's exchange lookup
    pointed at the exchange so ``_update_bindings`` binds there.
    """
    name = f"test-update-bindings-{uuid.uuid4()}"
    channel = await live_broker_connection.channel()
    try:
        exchange = await channel.declare_exchange(name, aio_pika.ExchangeType.TOPIC)
        queue = await channel.declare_queue(name, exclusive=True)
        mocker.patch.object(
            RabbitMQBase.connector, "get_exchange", return_value=exchange
        )
        yield channel, exchange, queue
    finally:
        await _delete_topology(live_broker_connection, name)


async def _update(topology, current_groups, new_groups):
    """Bind ``current_groups``' keys, then update the queue to ``new_groups``."""
    channel, exchange, queue = topology
    for key in binding_keys_from_filters(current_groups):
        await queue.bind(exchange, key)

    await RabbitMQBase._update_bindings(channel, queue, current_groups, new_groups)


async def _publish_and_collect(topology, *paths) -> list[str]:
    """
    Publish one event per path, in order, and return the paths of the events
    the queue received, up to and including the last one published.

    Ordering makes the last path a sentinel. Messages published on one
    channel through one exchange reach a queue in publish order, so once the
    last event arrives, any earlier event the broker routed is already in the
    list. That turns "was not delivered" into a check that finishes as soon
    as the sentinel arrives instead of a fixed wait. When the sentinel never
    arrives, the wait ends after ``DELIVERY_TIMEOUT_S`` and the list lacks it.
    """
    _, exchange, queue = topology
    for path in paths:
        await exchange.publish(
            aio_pika.Message(body=path.encode()),
            routing_key=routing.routing_key(STORAGE_CREATED, path),
        )

    received = []
    try:
        async with asyncio.timeout(DELIVERY_TIMEOUT_S):
            async with queue.iterator(no_ack=True) as messages:
                async for message in messages:
                    received.append(message.body.decode())
                    if received[-1] == paths[-1]:
                        break
    except TimeoutError:
        pass

    return received


@pytest.mark.asyncio
class TestAddingAFolderToAGroup:
    @pytest_asyncio.fixture
    async def grown(self, topology):
        await _update(
            topology,
            [_storage_group(_FOLDER_A)],
            [_storage_group(_FOLDER_A, _FOLDER_B)],
        )
        return topology

    async def test_still_delivers_events_in_the_kept_folder(self, grown):
        assert await _publish_and_collect(grown, _EVENT_IN_A) == [_EVENT_IN_A]

    async def test_delivers_events_in_the_added_folder(self, grown):
        assert await _publish_and_collect(grown, _EVENT_IN_B) == [_EVENT_IN_B]


@pytest.mark.asyncio
class TestDroppingAFolderFromAGroup:
    @pytest_asyncio.fixture
    async def shrunk(self, topology):
        await _update(
            topology,
            [_storage_group(_FOLDER_A, _FOLDER_B)],
            [_storage_group(_FOLDER_A)],
        )
        return topology

    async def test_still_delivers_events_in_the_kept_folder(self, shrunk):
        assert await _publish_and_collect(shrunk, _EVENT_IN_A) == [_EVENT_IN_A]

    async def test_stops_delivering_events_in_the_dropped_folder(self, shrunk):
        # The kept folder's event, published last, is the sentinel: its
        # arrival bounds the wait for the dropped folder's event.
        received = await _publish_and_collect(shrunk, _EVENT_IN_B, _EVENT_IN_A)

        assert received == [_EVENT_IN_A]
