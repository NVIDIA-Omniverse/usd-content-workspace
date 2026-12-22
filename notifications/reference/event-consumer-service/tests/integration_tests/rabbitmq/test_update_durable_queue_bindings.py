# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REAL-broker tests for ``DurableQueueConsumer.update_queue`` in both modes of
the RabbitMQ management API switch.

With the switch on, this is the regression arm for the incident the update
was changed for. The incident: a durable queue held a binding
its client did not know about -- one a concurrent create had added, or one
added out of band -- and because an update diffed against the filters the
CLIENT said the queue had, nothing ever removed it, so the queue kept
receiving events no filter of the client's selected. With the switch on, an
update reads the queue's real bindings through the RabbitMQ management API and
replaces them. An update diffing against the client's record could not pass
the out-of-band cases below: it has no way to learn of the stray binding, so
the binding would stay and its events keep arriving.

With the switch off, the product default, the update diffs the client's
``current_filter_groups`` against its ``new_filter_groups``, as it did before
1.13, and never calls the management API. Its classes pin the trade-off that
mode accepts (a binding the client never names survives), and that RabbitMQ
treats unbinding a key the queue never held as a no-op, on both CI brokers,
so a client's over-broad record cannot fail the update. They observe the
bindings through deliveries alone, so they need no management API.

What runs for real: the broker, the ``events`` exchange, ``update_queue``
itself and, with the switch on, the management API and the bindings reader in
``app.lib.rabbitmq.management_api`` (over its own aiohttp session). What is
substituted: the channel the connector would lend comes from this module's own
live connection, and ``RabbitMQBase.get_queue`` hands back the queue this
module declared, because the suite's autouse fakes replace the connector's
AMQP connection and the queue lookup. The management API is reached with the
settings ``tests/conftest.py`` derives from the AMQP URI
(``http://<amqp host>:15672``, the AMQP userinfo or ``guest``) unless the
environment sets them.

Each test declares its own uuid-named, exclusive queue, bound to the shared
``events`` exchange with keys derived from uuid-named folders, so parallel
workers cannot route into each other's queues.

The switch-on classes require the management API: CI's ``integration:`` job
runs the ``rabbitmq:<version>-management`` image with
``OMNI_EVENTS_REQUIRE_LIVE_BROKER`` set, and there an unreachable API FAILS
them rather than skipping them. Without that variable (a dev box without the
management plugin), they skip.

The least-privilege arm also needs credentials that may create a user. It
skips when the management credential cannot -- that is a rig limitation, not a
product failure.
"""

import asyncio
import json
import urllib.parse
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import aio_pika
import aiohttp
import pytest
import pytest_asyncio
from notification_common.http_client.http_client import http_client
from notification_common.rabbitmq import routing
from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector
from notification_common.storage.event_types import STORAGE_CREATED
from pydantic import SecretStr

from app.config import settings
from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from app.lib.rabbitmq.durable_queue_consumer import DurableQueueConsumer
from app.lib.rabbitmq.management_api import read_queue_binding_keys
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from public_scripts.apply_queue_policy import parse_amqp_uri
from tests.integration_tests.rabbitmq.conftest import _live_broker_required

EVENTS_EXCHANGE = RabbitMQConnector.EXCHANGE_NAME

# How long to wait for the last published event to come back. Generous
# against CI broker latency; only a failing test waits it out.
DELIVERY_TIMEOUT_S = 10.0

# Per management call made by this module's own checks (not the reader's).
MANAGEMENT_TIMEOUT_S = 10.0


def _storage_group(*folders: str) -> FilterGroup:
    """One STORAGE_CREATED group watching ``folders`` with lazy filters."""
    filters = tuple(
        ResourceFilter(filter_type=FilterType.STARTS_WITH_LAZY, resource_id=folder)
        for folder in folders
    )
    return FilterGroup(event_type=STORAGE_CREATED, filters=filters)


def _event_in(folder: str) -> str:
    """A file directly inside ``folder``, which a lazy filter on it covers."""
    return f"{folder}scene.usd"


def _management_base() -> tuple[str, aiohttp.BasicAuth]:
    live = settings.settings
    return (
        live.rabbitmq_management_url.rstrip("/"),
        aiohttp.BasicAuth(
            live.rabbitmq_management_username,
            live.rabbitmq_management_password.get_secret_value(),
        ),
    )


def _vhost_segment() -> str:
    return urllib.parse.quote(
        parse_amqp_uri(settings.settings.rabbitmq_uri)[1], safe=""
    )


async def _management(
    session, method, path, body=None, auth=None
) -> tuple[int, object]:
    """One management API call, with the configured credential by default."""
    base_url, configured_auth = _management_base()
    auth = auth or configured_auth
    async with asyncio.timeout(MANAGEMENT_TIMEOUT_S):
        async with session.request(
            method,
            f"{base_url}{path}",
            auth=auth,
            data=None if body is None else json.dumps(body),
            headers={"content-type": "application/json"},
        ) as response:
            raw = await response.read()
            return response.status, (json.loads(raw) if raw else None)


async def _require_management_api(session) -> None:
    """Fail (CI) or skip (dev box) unless the management API answers."""
    base_url, _auth = _management_base()
    try:
        status, _body = await _management(session, "GET", "/api/overview")
    except (aiohttp.ClientError, TimeoutError) as exc:
        problem = f"RabbitMQ management API unreachable at {base_url!r} ({exc!r})"
    else:
        if status == 200:
            return
        problem = f"RabbitMQ management API at {base_url!r} answered HTTP {status}"

    if _live_broker_required():
        pytest.fail(
            f"{problem}; a live broker with the management plugin is required "
            "for the switch-on classes, because UpdateDurableQueue with the "
            "management API switch on reads bindings through it"
        )
    pytest.skip(
        f"{problem}. UpdateDurableQueue with the management API switch on "
        "reads a queue's bindings through it, so the switch-on classes cannot "
        "run without it; the switch-off classes still run. Enable the "
        "management plugin, or point OMNI_EVENTS_RABBITMQ_MANAGEMENT_URL at a "
        "broker that has it."
    )


async def _listed_bindings(session, queue_name: str) -> list[dict]:
    """Every binding the management API lists from ``events`` to the queue."""
    status, rows = await _management(
        session,
        "GET",
        f"/api/bindings/{_vhost_segment()}/e/{EVENTS_EXCHANGE}/q/"
        f"{urllib.parse.quote(queue_name, safe='')}",
    )
    assert status == 200, f"listing bindings returned HTTP {status}: {rows!r}"
    return rows


async def _publish_and_collect(rig, *paths) -> list[str]:
    """
    Publish one event per path, in order, and return the paths of the events
    the queue received, up to and including the last one published.

    Messages published on one channel through one exchange reach a queue in
    publish order, so the last path is a sentinel: once it arrives, every
    earlier event the broker routed is already in the list, and "was not
    delivered" is decided without a fixed wait.
    """
    for path in paths:
        await rig.exchange.publish(
            aio_pika.Message(body=path.encode()),
            routing_key=routing.routing_key(STORAGE_CREATED, path),
        )

    received = []
    try:
        async with asyncio.timeout(DELIVERY_TIMEOUT_S):
            async with rig.queue.iterator(no_ack=True) as messages:
                async for message in messages:
                    received.append(message.body.decode())
                    if received[-1] == paths[-1]:
                        break
    except TimeoutError:
        pass

    return received


@pytest_asyncio.fixture
async def queue_rig(live_broker_connection, mocker):
    """
    A uuid-named durable-queue stand-in on the real ``events`` exchange, with
    ``update_queue`` wired to it and the reader given a real HTTP session. It
    needs no management API; ``rig`` adds that requirement.
    """
    session = aiohttp.ClientSession()
    channel = None
    queue = None
    try:
        channel = await live_broker_connection.channel()
        # Idempotent, with the arguments the service's connector declares it
        # with, so it neither conflicts with nor replaces the shared exchange.
        exchange = await channel.declare_exchange(
            EVENTS_EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
        )
        queue_id = f"test-update-bindings-{uuid.uuid4()}"
        queue = await channel.declare_queue(f"event-queue:{queue_id}", exclusive=True)

        @asynccontextmanager
        async def _lend_channel(durable_pool=False):
            yield channel

        mocker.patch.object(
            DurableQueueConsumer.connector, "get_channel", side_effect=_lend_channel
        )
        mocker.patch.object(RabbitMQBase, "get_queue", return_value=queue)
        mocker.patch.object(http_client, "session", session)

        folders = f"/{uuid.uuid4()}/"
        yield SimpleNamespace(
            session=session,
            exchange=exchange,
            queue=queue,
            queue_id=queue_id,
            folder_a=f"{folders}a/",
            folder_b=f"{folders}b/",
            folder_s=f"{folders}s/",
        )
    finally:
        if queue is not None:
            try:
                await queue.delete(if_unused=False, if_empty=False)
            except Exception:  # noqa: BLE001 - cleanup is best-effort
                pass
        if channel is not None:
            try:
                await channel.close()
            except Exception:  # noqa: BLE001 - cleanup is best-effort
                pass
        await session.close()


@pytest_asyncio.fixture
async def rig(queue_rig, management_api_on):
    """``queue_rig`` with the management API switch on and the API required."""
    await _require_management_api(queue_rig.session)
    return queue_rig


async def _bind_keys(rig, keys, arguments=None):
    for key in keys:
        await rig.queue.bind(rig.exchange, key, arguments=arguments)


@pytest.mark.asyncio
class TestUpdateReplacesAQueuesFilters:
    """
    With the switch on: the queue holds filter A's keys (as create left them)
    plus an argument-less binding S the client never named. The update is to
    filter B, with no record of the current filters at all.
    """

    @pytest_asyncio.fixture
    async def updated(self, rig):
        await _bind_keys(rig, binding_keys_from_filters([_storage_group(rig.folder_a)]))
        await _bind_keys(rig, binding_keys_from_filters([_storage_group(rig.folder_s)]))

        await DurableQueueConsumer.update_queue(
            rig.queue_id, [_storage_group(rig.folder_b)], current_filter_groups=[]
        )
        return rig

    async def test_the_broker_lists_exactly_the_new_filters_keys(self, updated):
        rows = await _listed_bindings(updated.session, updated.queue.name)

        assert {row["routing_key"] for row in rows} == set(
            binding_keys_from_filters([_storage_group(updated.folder_b)])
        )

    async def test_delivers_events_the_new_filter_selects(self, updated):
        event_b = _event_in(updated.folder_b)

        assert await _publish_and_collect(updated, event_b) == [event_b]

    async def test_stops_delivering_events_only_the_old_filter_selected(self, updated):
        # B's event, published last, is the sentinel bounding the wait.
        event_b = _event_in(updated.folder_b)

        received = await _publish_and_collect(
            updated, _event_in(updated.folder_a), event_b
        )

        assert received == [event_b]

    async def test_stops_delivering_events_only_the_unnamed_binding_selected(
        self, updated
    ):
        # The incident itself: S was never in any filter set the client sent.
        event_b = _event_in(updated.folder_b)

        received = await _publish_and_collect(
            updated, _event_in(updated.folder_s), event_b
        )

        assert received == [event_b]

    async def test_repeating_the_update_leaves_the_bindings_as_they_are(self, updated):
        before = await _listed_bindings(updated.session, updated.queue.name)

        await DurableQueueConsumer.update_queue(
            updated.queue_id,
            [_storage_group(updated.folder_b)],
            current_filter_groups=[],
        )

        after = await _listed_bindings(updated.session, updated.queue.name)
        assert {row["routing_key"] for row in after} == {
            row["routing_key"] for row in before
        }


@pytest.mark.asyncio
class TestUpdateLeavesABindingThatCarriesArguments:
    """
    With the switch on: the service never creates a binding with arguments, so
    it never removes one: something else made it.
    """

    async def test_the_binding_survives_the_update(self, rig):
        (key_s,) = binding_keys_from_filters([_storage_group(rig.folder_s)])
        await _bind_keys(rig, [key_s], arguments={"x-made-by": "an-operator"})

        await DurableQueueConsumer.update_queue(
            rig.queue_id, [_storage_group(rig.folder_b)], current_filter_groups=[]
        )

        rows = await _listed_bindings(rig.session, rig.queue.name)
        assert [row["routing_key"] for row in rows if row["arguments"]] == [key_s]


@pytest.mark.asyncio
class TestUpdateMovesAQueuesFiltersFromTheClientRecord:
    """
    With the switch off: the queue holds filter A's keys plus an argument-less
    binding S the client never named. The update names A as the current set
    and B as the new one.
    """

    async def _update(self, rig):
        await DurableQueueConsumer.update_queue(
            rig.queue_id,
            [_storage_group(rig.folder_b)],
            current_filter_groups=[_storage_group(rig.folder_a)],
        )

    @pytest_asyncio.fixture
    async def updated(self, queue_rig):
        await _bind_keys(
            queue_rig, binding_keys_from_filters([_storage_group(queue_rig.folder_a)])
        )
        await _bind_keys(
            queue_rig, binding_keys_from_filters([_storage_group(queue_rig.folder_s)])
        )

        await self._update(queue_rig)
        return queue_rig

    async def test_delivers_events_the_new_filter_selects(self, updated):
        event_b = _event_in(updated.folder_b)

        assert await _publish_and_collect(updated, event_b) == [event_b]

    async def test_stops_delivering_events_only_the_current_filter_selected(
        self, updated
    ):
        # B's event, published last, is the sentinel bounding the wait.
        event_b = _event_in(updated.folder_b)

        received = await _publish_and_collect(
            updated, _event_in(updated.folder_a), event_b
        )

        assert received == [event_b]

    async def test_keeps_delivering_events_the_unnamed_binding_selects(self, updated):
        # The trade-off the default mode accepts: S was never in any filter
        # set the client sent, so nothing unbinds it.
        event_s = _event_in(updated.folder_s)
        event_b = _event_in(updated.folder_b)

        received = await _publish_and_collect(updated, event_s, event_b)

        assert received == [event_s, event_b]

    async def test_repeating_the_update_changes_what_is_delivered_by_nothing(
        self, updated
    ):
        # The repeat binds B again and unbinds A again, both no-ops.
        await self._update(updated)
        event_s = _event_in(updated.folder_s)
        event_b = _event_in(updated.folder_b)

        received = await _publish_and_collect(
            updated, _event_in(updated.folder_a), event_s, event_b
        )

        assert received == [event_s, event_b]


@pytest.mark.asyncio
class TestUpdateWithACurrentSetNamingAKeyTheQueueNeverHad:
    """
    With the switch off: the client's current set names A, which the queue
    holds, and N, which it never held. RabbitMQ answers an unbind of a missing
    binding with ok, so the update succeeds; this pins that on both CI
    brokers. A broker that refused it would fail the update with a
    channel-level error.
    """

    async def _update(self, rig):
        await _bind_keys(rig, binding_keys_from_filters([_storage_group(rig.folder_a)]))
        never_bound = f"/{uuid.uuid4()}/n/"

        return await DurableQueueConsumer.update_queue(
            rig.queue_id,
            [_storage_group(rig.folder_b)],
            current_filter_groups=[
                _storage_group(rig.folder_a),
                _storage_group(never_bound),
            ],
        )

    async def test_the_update_succeeds(self, queue_rig):
        assert await self._update(queue_rig) is None

    async def test_delivers_events_the_new_filter_selects(self, queue_rig):
        await self._update(queue_rig)
        event_b = _event_in(queue_rig.folder_b)

        assert await _publish_and_collect(queue_rig, event_b) == [event_b]

    async def test_stops_delivering_events_only_the_held_current_filter_selected(
        self, queue_rig
    ):
        await self._update(queue_rig)
        event_b = _event_in(queue_rig.folder_b)

        received = await _publish_and_collect(
            queue_rig, _event_in(queue_rig.folder_a), event_b
        )

        assert received == [event_b]


@pytest.mark.asyncio
class TestReaderWithALeastPrivilegeCredential:
    """
    The documented minimum credential -- a user tagged ``management`` with a
    permission entry on the vhost whose three patterns are empty -- can list
    the queue's bindings.
    """

    @pytest_asyncio.fixture
    async def least_privilege_user(self, rig, mocker):
        name = f"test-bindings-reader-{uuid.uuid4()}"
        password = f"pw-{uuid.uuid4()}"
        user_path = f"/api/users/{urllib.parse.quote(name, safe='')}"
        # Kept for the teardown, which runs while the settings still name the
        # least-privilege user.
        _base_url, admin_auth = _management_base()

        status, body = await _management(
            rig.session, "PUT", user_path, {"password": password, "tags": "management"}
        )
        if status in (401, 403):
            pytest.skip(
                "creating a management user needs an administrator credential; "
                f"the configured one answered HTTP {status}"
            )
        assert status in (201, 204), f"creating the user returned {status}: {body!r}"

        try:
            status, body = await _management(
                rig.session,
                "PUT",
                f"/api/permissions/{_vhost_segment()}/"
                f"{urllib.parse.quote(name, safe='')}",
                {"configure": "", "write": "", "read": ""},
            )
            assert status in (
                201,
                204,
            ), f"granting empty permissions returned {status}: {body!r}"

            live = settings.settings
            mocker.patch.object(live, "rabbitmq_management_username", name)
            mocker.patch.object(
                live, "rabbitmq_management_password", SecretStr(password)
            )
            yield name
        finally:
            await _management(rig.session, "DELETE", user_path, auth=admin_auth)

    async def test_lists_the_queues_bindings(self, rig, least_privilege_user):
        keys = binding_keys_from_filters([_storage_group(rig.folder_a)])
        await _bind_keys(rig, keys)

        assert await read_queue_binding_keys(rig.queue.name) == frozenset(keys)
