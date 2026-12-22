# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REAL-broker tests for the durable refusal signal in
``app.lib.rabbitmq.durable_denials``.

Three arms:

- The connect-time check, ``check_storage_grants``, reads a queue's bindings
  through the real management API and matches them against the storage event
  types. The unit tests feed the matcher keys derived in-process; this arm
  feeds it the keys the broker actually reports, for a queue bound to one
  storage type and one non-storage type, with only the delete grant refused.
- The per-event reporter, ``DurableDenialReporter``, is driven by the REAL
  ``_consume_with_client_acks`` over a real queue holding N events the
  principal is refused and M it is allowed, with the REAL durable per-event
  decision. The client must get exactly the M, the queue must end empty (the
  refused events were acked away, not requeued), the counter must be called
  N times and the lines' ``dropped_events`` must sum to N once the reporter
  is closed.
- A spelling variant of a storage type (``OMNI.STORAGE.DIR_DELETED``) is
  published through the real ``events`` topic exchange with the routing key
  ``routing.routing_key`` builds for it, into a queue bound only for the
  canonical type, and consumed by the same real loop and decision. It must
  reach the queue; with the delete grant refused it must be refused, and
  counted and logged under the canonical type; with the grant held it must
  be yielded with the event type it was published with.

What is substituted: ``permissions_client.can`` (the permission service),
which refuses only the delete action (or, for the variant arm's held case,
nothing); the metrics singleton the reporter
counts through, replaced by an autospec mock so its calls can be counted; and,
as in the sibling live modules, the connector's AMQP connection, which is
pointed at this module's own live connection so the loop's liveness poll sees
a live broker.

The real consume loop is captured at import time, before the autouse
``mock_queue_iterator`` fixture in ``tests/integration_tests/conftest.py``
replaces the attribute, and so is the real durable per-event decision, which
the autouse ``before_each`` fixture in ``tests/conftest.py`` replaces.

Queues are uuid-named and exclusive, and the storage binding is on a
uuid-named folder, so parallel workers cannot route into each other's queues.

No broker: ``OMNI_EVENTS_REQUIRE_LIVE_BROKER`` decides, via
``_connect_or_skip`` in this package's ``conftest.py`` -- set means a hard
failure, unset means a clean skip. The management API arm also skips (or, with
that variable set, fails) when the management API does not answer.
"""

import asyncio
import json
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import call

import aio_pika
import aiohttp
import pytest
import pytest_asyncio
from notification_common.config.common_settings import common_settings
from notification_common.rabbitmq import routing
from notification_common.storage.event_types import STORAGE_DIR_DELETED

from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from app.lib.permissions import permissions
from app.lib.rabbitmq import durable_denials, management_api
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.durable_denials import (
    DurableDenialReporter,
    GrantCheckDedup,
    check_storage_grants,
)
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.integration_tests.rabbitmq.queue_counts import (
    ready_count,
    wait_for_ready_count,
)
from tests.integration_tests.rabbitmq.test_update_durable_queue_bindings import (
    EVENTS_EXCHANGE,
    _require_management_api,
)

# Captured at import time, before the autouse fixtures replace them. Calling
# these references runs the REAL consume loop and the REAL durable decision.
_REAL_CONSUME_WITH_CLIENT_ACKS = RabbitMQBase._consume_with_client_acks
_REAL_CAN_CONSUME_DURABLE_QUEUE_EVENT = permissions.can_consume_durable_queue_event

DELETE_ACTION = "consume-all-storage-delete-events"
NON_STORAGE_EVENT_TYPE = "test.denial-signal.other"
PRINCIPAL = "denial-signal-principal"

# The refused and allowed events published into the consume arm's queue.
REFUSED_EVENTS = 5
ALLOWED_EVENTS = 3

# How long to wait for each allowed event, and for the loop's cleanup. Generous
# against CI broker latency; only a failing test waits it out.
DELIVERY_TIMEOUT_S = 10.0

GRANT_GAP_LINE_PREFIX = "Durable queue consumer lacks a storage permission"
DENIAL_LINE_PREFIX = "Durable queue events dropped by authorization"

#: A spelling of ``STORAGE_DIR_DELETED`` that routing delivers to its bindings.
VARIANT_EVENT_TYPE = STORAGE_DIR_DELETED.upper()


@pytest.fixture
def refused_delete_grant(mocker):
    """Permissions on, with only the storage delete action refused."""
    mocker.patch.object(common_settings, "permissions_enabled", True)

    async def _can(action, *_args, **_kwargs):
        return action != DELETE_ACTION

    mocker.patch.object(permissions.permissions_client, "can", side_effect=_can)


@pytest.fixture
def metrics(mocker):
    return mocker.patch.object(
        durable_denials, "durable_authorization_metrics", autospec=True
    )


@pytest.fixture
def denial_logs(caplog):
    with caplog.at_level(logging.DEBUG, logger=durable_denials.logger.name):
        yield caplog


@pytest_asyncio.fixture
async def bound_queue(live_broker_connection):
    """
    A uuid-named queue on the real ``events`` exchange, bound for
    ``omni.storage.dir_deleted`` under a uuid folder and for one non-storage
    type. The check reads the bindings through the management API module's
    own session, which teardown closes.
    """
    session = aiohttp.ClientSession()
    channel = None
    queue = None
    try:
        await _require_management_api(session)

        channel = await live_broker_connection.channel()
        exchange = await channel.declare_exchange(
            EVENTS_EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
        )
        queue_id = f"test-denial-signal-{uuid.uuid4()}"
        queue = await channel.declare_queue(f"event-queue:{queue_id}", exclusive=True)

        groups = [
            FilterGroup(
                event_type=STORAGE_DIR_DELETED,
                filters=(
                    ResourceFilter(
                        filter_type=FilterType.STARTS_WITH_LAZY,
                        resource_id=f"/{uuid.uuid4()}/",
                    ),
                ),
            ),
            FilterGroup(
                event_type=NON_STORAGE_EVENT_TYPE,
                filters=(ResourceFilter(filter_type=FilterType.EQ, resource_id="r"),),
            ),
        ]
        for key in binding_keys_from_filters(groups):
            await queue.bind(exchange, key)

        yield SimpleNamespace(queue_id=queue_id, queue=queue)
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
        await management_api.close_session()


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestCheckStorageGrantsAgainstTheBrokersBindings:
    """
    The check runs only while the RabbitMQ management API switch is on, which
    this class turns on.
    """

    @pytest_asyncio.fixture
    async def grant_gap_lines(
        self, bound_queue, refused_delete_grant, metrics, denial_logs, mocker
    ):
        mocker.patch.object(durable_denials, "grant_check_dedup", GrantCheckDedup())

        await check_storage_grants(
            bound_queue.queue_id, bound_queue.queue.name, PRINCIPAL
        )

        return [
            r for r in denial_logs.records if r.msg.startswith(GRANT_GAP_LINE_PREFIX)
        ]

    async def test_warns_once_for_the_refused_delete_action(self, grant_gap_lines):
        assert [(r.levelno, r.action) for r in grant_gap_lines] == [
            (logging.WARNING, DELETE_ACTION)
        ]

    async def test_names_the_storage_type_the_bindings_select(self, grant_gap_lines):
        assert [r.event_types for r in grant_gap_lines] == [STORAGE_DIR_DELETED]

    async def test_counts_one_grant_gap(self, grant_gap_lines, metrics):
        metrics.record_grant_gap.assert_called_once_with(DELETE_ACTION)


def _event(event_type: str) -> aio_pika.Message:
    body = {"event_type": event_type, "resource_id": f"/{uuid.uuid4()}/scene.usd"}
    return aio_pika.Message(body=json.dumps(body).encode())


def _denial_lines(logs) -> list:
    """The refusal lines ``logs`` captured, in order."""
    return [r for r in logs.records if r.msg.startswith(DENIAL_LINE_PREFIX)]


async def _drive_episode(connection, publish, deliveries: int) -> SimpleNamespace:
    """
    Declare a fresh uuid-named exclusive queue, let ``publish`` fill it, and
    consume it through the real loop, with the real durable decision and a
    real reporter, until ``deliveries`` events have been yielded. Then close
    the loop and the reporter, and read how many messages the queue still
    holds. The queue and the channel are removed on every exit path.

    :param publish: An ``async (channel, queue)`` callable that publishes the
        episode's events and returns a dict of fields to add to the result.
    :return: The yielded ``EventMessage``s as ``received``, the queue's ready
        message count at the end as ``remaining``, and ``publish``'s fields.
    """
    # Publisher confirms (aio_pika's default, made explicit): each publish
    # returns only once the broker has routed the message, which the ready
    # counts read after a publish rely on.
    channel = await connection.channel(publisher_confirms=True)
    queue = None
    generator = None
    try:
        queue_id = f"test-denial-signal-{uuid.uuid4()}"
        queue = await channel.declare_queue(f"event-queue:{queue_id}", exclusive=True)

        published = await publish(channel, queue)

        reporter = DurableDenialReporter(queue_id, PRINCIPAL)
        ack_tracker = AckTracker()
        cleaned_up = asyncio.Event()

        async def _on_cleanup_complete():
            cleaned_up.set()

        generator = _REAL_CONSUME_WITH_CLIENT_ACKS(
            queue,
            _REAL_CAN_CONSUME_DURABLE_QUEUE_EVENT,
            ack_tracker,
            on_cleanup_complete=_on_cleanup_complete,
            on_denied=reporter.record,
        )

        received = []
        async with asyncio.timeout(DELIVERY_TIMEOUT_S * deliveries):
            while len(received) < deliveries:
                event_message = await anext(generator)
                received.append(event_message)
                await ack_tracker.ack(event_message.delivery_tag)

        await generator.aclose()
        generator = None
        async with asyncio.timeout(DELIVERY_TIMEOUT_S):
            await cleaned_up.wait()
        reporter.close()

        # Read once, from the broker, now that the loop's cleanup is done:
        # every delivery was settled on this channel before this read, so a
        # refused event that was requeued rather than acked away counts here.
        remaining = await ready_count(channel, queue.name)

        return SimpleNamespace(received=received, remaining=remaining, **published)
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
async def consume_episode(
    live_consume_loop, refused_delete_grant, metrics, denial_logs
):
    """
    Publish the refused events, then the allowed ones, into a fresh queue,
    and consume them through the real loop with a real reporter.

    Published in that order on one channel, so they arrive in that order:
    once the last allowed event has been yielded, every refused event before
    it has been decided and acked away.
    """

    async def _publish(channel, queue):
        for _ in range(REFUSED_EVENTS):
            await channel.default_exchange.publish(
                _event(STORAGE_DIR_DELETED), routing_key=queue.name
            )
        for _ in range(ALLOWED_EVENTS):
            await channel.default_exchange.publish(
                _event(NON_STORAGE_EVENT_TYPE), routing_key=queue.name
            )
        return {}

    episode = await _drive_episode(live_consume_loop, _publish, ALLOWED_EVENTS)
    episode.denial_lines = _denial_lines(denial_logs)
    return episode


@pytest.mark.asyncio
class TestTheReporterOverTheRealConsumeLoop:
    async def test_the_client_gets_only_the_allowed_events(self, consume_episode):
        assert [m.message["event_type"] for m in consume_episode.received] == [
            NON_STORAGE_EVENT_TYPE
        ] * ALLOWED_EVENTS

    async def test_the_queue_ends_empty(self, consume_episode):
        assert consume_episode.remaining == 0

    async def test_every_refused_event_is_counted(self, consume_episode, metrics):
        assert (
            metrics.record_event_denied.call_args_list
            == [call(STORAGE_DIR_DELETED, "missing_storage_grant")] * REFUSED_EVENTS
        )

    async def test_the_lines_drop_counts_sum_to_the_refused_events(
        self, consume_episode
    ):
        assert (
            sum(r.dropped_events for r in consume_episode.denial_lines)
            == REFUSED_EVENTS
        )


@pytest.fixture
def held_delete_grant(mocker):
    """Permissions on, with every action granted; the spy on the service."""
    mocker.patch.object(common_settings, "permissions_enabled", True)
    return mocker.patch.object(permissions.permissions_client, "can", return_value=True)


async def _publish_variant_then_marker(channel, queue) -> dict:
    """
    Bind ``queue`` on the real ``events`` exchange for the canonical
    ``STORAGE_DIR_DELETED`` under a uuid folder and for the marker's type,
    then publish one ``VARIANT_EVENT_TYPE`` event in that folder and one
    marker event through the exchange, each with the routing key
    ``routing.routing_key`` builds for it.

    The marker is published last on the same channel, so once it has been
    yielded the variant before it has been decided.

    :return: The variant's body as ``variant_body``, and as ``reached`` the
        queue's ready message count after the variant alone was published,
        read until it reaches 1 or a bounded time passes.
    """
    exchange = await channel.declare_exchange(
        EVENTS_EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
    )
    # A storage filter group selects a folder's contents: a resource id
    # ending in "/" with a filter type other than EQ.
    folder = f"/{uuid.uuid4()}/"
    variant_resource = f"{folder}scene.usd"
    marker_resource = f"/{uuid.uuid4()}/marker.usd"
    groups = [
        FilterGroup(
            event_type=STORAGE_DIR_DELETED,
            filters=(
                ResourceFilter(
                    filter_type=FilterType.STARTS_WITH_LAZY, resource_id=folder
                ),
            ),
        ),
        FilterGroup(
            event_type=NON_STORAGE_EVENT_TYPE,
            filters=(
                ResourceFilter(filter_type=FilterType.EQ, resource_id=marker_resource),
            ),
        ),
    ]
    for key in binding_keys_from_filters(groups):
        await queue.bind(exchange, key)

    variant_body = {"event_type": VARIANT_EVENT_TYPE, "resource_id": variant_resource}
    await exchange.publish(
        aio_pika.Message(body=json.dumps(variant_body).encode()),
        routing_key=routing.routing_key(VARIANT_EVENT_TYPE, variant_resource),
    )
    reached = await wait_for_ready_count(channel, queue.name, expected=1)

    marker_body = {"event_type": NON_STORAGE_EVENT_TYPE, "resource_id": marker_resource}
    await exchange.publish(
        aio_pika.Message(body=json.dumps(marker_body).encode()),
        routing_key=routing.routing_key(NON_STORAGE_EVENT_TYPE, marker_resource),
    )
    return {"variant_body": variant_body, "reached": reached}


@pytest_asyncio.fixture
async def refused_variant_episode(
    live_consume_loop, refused_delete_grant, metrics, denial_logs
):
    """The variant with the delete grant refused: only the marker is yielded."""
    episode = await _drive_episode(
        live_consume_loop, _publish_variant_then_marker, deliveries=1
    )
    episode.denial_lines = _denial_lines(denial_logs)
    return episode


@pytest_asyncio.fixture
async def held_variant_episode(live_consume_loop, held_delete_grant, metrics):
    """The variant with every grant held: the variant and the marker are yielded."""
    return await _drive_episode(
        live_consume_loop, _publish_variant_then_marker, deliveries=2
    )


@pytest.mark.asyncio
class TestASpellingVariantRefusedOverTheRealExchange:
    async def test_the_variant_reaches_the_canonical_types_queue(
        self, refused_variant_episode
    ):
        assert refused_variant_episode.reached == 1

    async def test_the_client_gets_only_the_marker(self, refused_variant_episode):
        assert [m.message["event_type"] for m in refused_variant_episode.received] == [
            NON_STORAGE_EVENT_TYPE
        ]

    async def test_the_refusal_is_counted_under_the_canonical_type(
        self, refused_variant_episode, metrics
    ):
        assert metrics.record_event_denied.call_args_list == [
            call(STORAGE_DIR_DELETED, "missing_storage_grant")
        ]

    async def test_the_refusal_is_logged_under_the_canonical_type(
        self, refused_variant_episode
    ):
        assert [r.event_type for r in refused_variant_episode.denial_lines] == [
            STORAGE_DIR_DELETED
        ]

    async def test_the_queue_ends_empty(self, refused_variant_episode):
        assert refused_variant_episode.remaining == 0


@pytest.mark.asyncio
class TestASpellingVariantAllowedOverTheRealExchange:
    async def test_the_decision_asks_for_the_canonical_types_grant(
        self, held_variant_episode, held_delete_grant
    ):
        # The marker's type has no configured permission, so the variant's
        # check is the only one that reaches the permission service.
        assert held_delete_grant.await_args_list == [call(DELETE_ACTION)]

    async def test_the_variant_is_yielded_with_its_published_event_type(
        self, held_variant_episode
    ):
        received = held_variant_episode.received[0]

        assert received.message["event_type"] == VARIANT_EVENT_TYPE

    async def test_the_variant_is_yielded_with_its_body_unchanged(
        self, held_variant_episode
    ):
        received = held_variant_episode.received[0]

        assert received.message == held_variant_episode.variant_body

    async def test_nothing_is_counted_as_refused(self, held_variant_episode, metrics):
        metrics.record_event_denied.assert_not_called()
