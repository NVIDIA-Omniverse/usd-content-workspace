# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REAL-broker tests for the queue a non-durable stream is declared with.

The unit tests in
``tests/app/lib/rabbitmq/rabbitmq_base/test_create_queue.py`` pin the
arguments ``RabbitMQBase._create_queue`` passes to ``declare_queue``. These
check what a live broker makes of them, through the production
``NonDurableQueueConsumer._create_queue``:

- ``TestTheBrokerRecordsTheProductionShape``: the management API reports the
  queue as broker-durable, not exclusive, not auto-delete, a classic queue,
  and expiring after the configured TTL. A transient non-exclusive queue is
  refused by RabbitMQ 4.3 and later by default, which is why the queue is
  broker-durable at all.
- ``TestReattachFromAnotherConnection``: once the declaring connection has
  closed, a second connection finds the queue by a passive declare and
  consumes the event that was routed to it in between. That is the property
  reconnect by token needs, and the one an exclusive queue breaks: the broker
  deletes an exclusive queue with its connection.
- ``TestExpiresOnceUnused``: with nothing consuming it, the broker deletes the
  queue once its TTL passes, so a broker-durable queue still goes away.

On a vhost whose default queue type is classic, a durable declare that names
no ``x-queue-type`` is classic too, so the ``type`` check here cannot catch a
declare that drops the type; the unit pin does. The management API's
``/api/deprecated-features/used`` is not checked: it reports what anything on
the broker uses, not what this module declared. The stronger check is the
broker's own: RabbitMQ 4.3 and later refuse a transient non-exclusive declare.

What is substituted: the queue's name, which carries this package's
test-owned prefix (``owned_names``) rather than a reconnect token, and the
exchange, a private topic exchange in place of the shared ``events`` exchange,
so a parallel worker cannot route into this module's queues. Teardown deletes
both through the management API.

The connections are opened with the real ``connect_robust`` (see this
package's ``conftest.py``), and ``OMNI_EVENTS_REQUIRE_LIVE_BROKER`` decides
whether a missing broker, or a missing management API, skips the module or
fails it. The management API is reached through this package's
``broker_management``, with the settings ``tests/conftest.py`` derives from the
AMQP URI unless the environment sets them.
"""

import asyncio
import urllib.parse
import uuid
from types import SimpleNamespace

import aio_pika
import aiohttp
import pytest
import pytest_asyncio
from notification_common.rabbitmq import routing
from notification_common.storage.event_types import STORAGE_CREATED

from app.config import settings
from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from app.lib.rabbitmq import NonDurableQueueConsumer
from tests.integration_tests.rabbitmq.broker_management import (
    management_request,
    require_management_api,
    vhost_segment,
)
from tests.integration_tests.rabbitmq.conftest import _connect_or_skip
from tests.integration_tests.rabbitmq.owned_names import owned_name

# Why this module needs the management API, for its skip or failure message.
MANAGEMENT_API_NEEDED_FOR = "this module reads the queue's broker record through it"

# How long to wait for the management API to list a queue just declared, and
# how often to ask. The broker lists it at once; the bound keeps a queue that
# never appeared from hanging the test.
QUEUE_LISTED_TIMEOUT_S = 10.0
POLL_INTERVAL_S = 0.2

# How long to wait for the event routed to the queue to come back out of it.
DELIVERY_TIMEOUT_S = 10.0

# The TTL ``TestExpiresOnceUnused`` declares its queue with, in seconds, and
# how long it waits for the broker to delete the queue. The broker deletes an
# unused queue at its x-expires deadline; the wait is several times the TTL so
# a loaded broker cannot flake it, and bounded so a queue that never expires
# fails as a timeout.
SHORT_TTL_S = 3
EXPIRY_TIMEOUT_S = 60.0


def _storage_group(folder: str) -> FilterGroup:
    """One STORAGE_CREATED group watching ``folder`` with a lazy filter."""
    return FilterGroup(
        event_type=STORAGE_CREATED,
        filters=(
            ResourceFilter(filter_type=FilterType.STARTS_WITH_LAZY, resource_id=folder),
        ),
    )


def _queue_path(name: str) -> str:
    return f"/api/queues/{vhost_segment()}/{urllib.parse.quote(name, safe='')}"


async def _queue_record(session, name: str) -> tuple[int, object]:
    """The management API's status and record for the queue."""
    return await management_request(session, "GET", _queue_path(name))


async def _await_queue_status(session, name: str, expected: int, timeout_s: float):
    """
    Read the queue's record until the API answers ``expected`` or the timeout
    passes, and return the last ``(status, record)`` read.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        status, record = await _queue_record(session, name)
        if status == expected or loop.time() >= deadline:
            return status, record
        await asyncio.sleep(POLL_INTERVAL_S)


async def _close_quietly(closable) -> None:
    try:
        await closable.close()
    except Exception:  # noqa: BLE001 - cleanup is best-effort
        pass


@pytest.fixture
def queue_ttl_seconds():
    """The TTL the queue is declared with: the setting's shipped default."""
    return settings.settings.non_durable_queue_ttl_seconds


@pytest_asyncio.fixture
async def declared_queue(queue_ttl_seconds, mocker):
    """
    A queue declared by the production non-durable ``_create_queue``, bound to
    a private topic exchange and listed by the management API.

    The declaring connection is left open; a test that needs the queue to
    outlive it closes it.
    """
    declaring_connection = await _connect_or_skip()
    session = aiohttp.ClientSession()
    name = owned_name("nd-queue-shape")
    exchange_name = owned_name("nd-queue-shape-exchange")
    try:
        await require_management_api(session, MANAGEMENT_API_NEEDED_FOR)

        channel = await declaring_connection.channel()
        exchange = await channel.declare_exchange(
            exchange_name, aio_pika.ExchangeType.TOPIC
        )
        mocker.patch.object(NonDurableQueueConsumer, "_queue_name", return_value=name)
        mocker.patch.object(
            NonDurableQueueConsumer.connector, "get_exchange", return_value=exchange
        )

        folder = f"/{uuid.uuid4()}/"
        await NonDurableQueueConsumer._create_queue(
            channel, [_storage_group(folder)], False
        )

        status, record = await _await_queue_status(
            session, name, 200, QUEUE_LISTED_TIMEOUT_S
        )
        if status != 200:
            pytest.fail(
                f"the management API never listed the declared queue: last "
                f"answer HTTP {status} {record!r}"
            )

        yield SimpleNamespace(
            name=name,
            exchange_name=exchange_name,
            event_path=f"{folder}scene.usd",
            record=record,
            session=session,
            declaring_connection=declaring_connection,
        )
    finally:
        await _close_quietly(declaring_connection)
        for path in (
            _queue_path(name),
            f"/api/exchanges/{vhost_segment()}/"
            f"{urllib.parse.quote(exchange_name, safe='')}",
        ):
            try:
                await management_request(session, "DELETE", path)
            except Exception:  # noqa: BLE001 - cleanup is best-effort
                pass
        await session.close()


@pytest.mark.asyncio
class TestTheBrokerRecordsTheProductionShape:
    """The broker's record of a freshly declared non-durable stream's queue."""

    async def test_is_broker_durable(self, declared_queue):
        assert declared_queue.record["durable"] is True

    async def test_is_not_exclusive(self, declared_queue):
        assert declared_queue.record["exclusive"] is False

    async def test_is_not_auto_delete(self, declared_queue):
        assert declared_queue.record["auto_delete"] is False

    async def test_is_a_classic_queue(self, declared_queue):
        assert declared_queue.record["type"] == "classic"

    async def test_expires_after_the_configured_ttl(
        self, declared_queue, queue_ttl_seconds
    ):
        expires = declared_queue.record["arguments"].get("x-expires")

        assert expires == queue_ttl_seconds * 1000


@pytest.mark.asyncio
class TestReattachFromAnotherConnection:
    """
    The declaring connection closes, an event is routed to the queue while
    nothing consumes it, and a second connection reattaches and reads it.
    """

    @pytest_asyncio.fixture
    async def reattached(self, declared_queue):
        """
        Records rather than asserts, so each test reads one outcome: the
        passive declare's error, if any, and the event body read back.
        """
        await declared_queue.declaring_connection.close()

        connection = await _connect_or_skip()
        try:
            channel = await connection.channel()
            exchange = await channel.get_exchange(
                declared_queue.exchange_name, ensure=False
            )
            # Not mandatory: if the queue went with its connection, the event
            # is unroutable, and the passive declare below is what records
            # that, rather than a returned publish erroring the fixture.
            await exchange.publish(
                aio_pika.Message(body=declared_queue.event_path.encode()),
                routing_key=routing.routing_key(
                    STORAGE_CREATED, declared_queue.event_path
                ),
                mandatory=False,
            )

            try:
                queue = await channel.declare_queue(
                    declared_queue.name, passive=True, robust=False
                )
            except Exception as exc:  # noqa: BLE001 - the error is the outcome
                return SimpleNamespace(passive_error=exc, received=None)

            received = None
            try:
                async with asyncio.timeout(DELIVERY_TIMEOUT_S):
                    async with queue.iterator(no_ack=True) as messages:
                        async for message in messages:
                            received = message.body.decode()
                            break
            except TimeoutError:
                pass
            return SimpleNamespace(passive_error=None, received=received)
        finally:
            await _close_quietly(connection)

    async def test_a_second_connection_finds_the_queue(self, reattached):
        assert reattached.passive_error is None

    async def test_a_second_connection_consumes_the_buffered_event(
        self, reattached, declared_queue
    ):
        assert reattached.received == declared_queue.event_path


@pytest.mark.asyncio
class TestExpiresOnceUnused:
    """
    With nothing consuming it, the broker deletes the queue at its TTL, even
    though the queue is broker-durable.
    """

    @pytest.fixture
    def queue_ttl_seconds(self, mocker):
        """A short TTL, so the expiry is observed in seconds."""
        mocker.patch.object(
            settings.settings, "non_durable_queue_ttl_seconds", SHORT_TTL_S
        )
        return SHORT_TTL_S

    async def test_the_broker_deletes_it_after_the_ttl(self, declared_queue):
        await declared_queue.declaring_connection.close()

        status, _record = await _await_queue_status(
            declared_queue.session, declared_queue.name, 404, EXPIRY_TIMEOUT_S
        )

        assert status == 404
