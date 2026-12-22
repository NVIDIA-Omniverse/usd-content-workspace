# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
A settle-side channel death narrows the event side's pending-read cleanup, an
unrelated settle failure leaves it whole, and a foreign release is not counted.
"""

import asyncio
import json

import aio_pika
import pytest
from unittest.mock import AsyncMock, MagicMock

from app.config import settings
from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.rabbitmq.consumer_liveness import (
    ConsumerCancelledError,
    ConsumerLiveness,
)
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase, rabbitmq_connector
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeDurableEventsWithAcksRequest,
    ManageDeadLetteredEventsRequest,
)
from tests.app.grpc.event_consumer_servicer.rpcs import (
    ACTION,
    DEAD_CHANNEL_QUEUE_ID,
    release_a_leaked_consumers_channel,
)
from tests.fixtures.consumer_liveness import (
    CONSUMER_LOSS_TIMEOUT_S,
    IDLE_POLL_NEVER_FIRES_SECONDS,
    PUMP_CONSUMER_TAG,
    PumpedQueue,
)
from tests.fixtures.pool_release import releases_of
from tests.fixtures.publish_confirmations import (
    publish_confirmed,
    publish_returned,
)
from tests.fixtures.broker_returns import returns_by_method

# A body both real consume loops turn into a response: the durable loop parses
# it into an EventMessage, the browse loop decodes it as a dead-letter, and
# both build an Event proto from it, which needs an event_type.
_PENDING_READ_EVENT_BODY = json.dumps(
    {
        "event_type": "asset.updated",
        "resource_id": "resource-1",
        "principal_identity": "user-1",
        "message": {"key": "value"},
    }
).encode("utf-8")

# The delivery the client settles, and the two that stay in flight. The
# in-flight ones are what the event side's cleanup would hand back on a
# healthy channel, so an assertion about them is vacuous without them.
_SETTLED_TAG = 1
_IN_FLIGHT_TAGS = (2, 3)


def _pending_read_headers():
    """A fresh x-death header set the browse loop decodes an origin queue from."""
    return {
        "x-death": [
            {
                "queue": "event-queue:origin",
                "reason": "rejected",
                "count": 1,
                "time": 1700000000,
                "exchange": "events",
                "routing-keys": ["events.foo"],
            }
        ],
        "x-delivery-count": 1,
    }


class _PendingReadProbe:
    """
    Observes whether the consume loop is waiting inside ``_next_message``.

    It wraps the loop's pump-queue getter -- the ``messages_queue.get()``
    that ``_next_message`` awaits under the liveness-poll timeout -- so the
    rig can SEE the event read is pending when the settle fails, rather than
    inferring it from a sleep. ``parked`` is set while a get is outstanding
    and cleared when it returns or is cancelled. A delivery already buffered
    takes ``_next_message``'s fast path and never reaches the getter.
    """

    def __init__(self):
        self.pending = False
        self.parked = asyncio.Event()
        self._instrumented = None

    def instrument(self, messages_queue):
        if self._instrumented is messages_queue:
            return
        self._instrumented = messages_queue
        real_get = messages_queue.get

        async def _get():
            self.pending = True
            self.parked.set()
            try:
                return await real_get()
            finally:
                self.pending = False
                self.parked.clear()

        messages_queue.get = _get


async def _within_deadline(awaitable, what):
    """Await ``awaitable``, failing by name rather than hanging the suite."""
    try:
        return await asyncio.wait_for(awaitable, timeout=CONSUMER_LOSS_TIMEOUT_S)
    except asyncio.TimeoutError:
        pytest.fail(f"{what} within {CONSUMER_LOSS_TIMEOUT_S}s")


def _channel_is_closed():
    return aio_pika.exceptions.ChannelInvalidStateError("channel is closed")


def _genuine_internal_bug():
    return ValueError("a genuine internal bug")


# How REPLAY's republish settles, as the keyword arguments of the rig's
# ``publish`` AsyncMock. The browse channel does not raise on an unroutable
# mandatory publish: the broker's return resolves it with the returned
# message, and only a Basic.Ack confirms it (see
# tests/fixtures/publish_confirmations.py).
def _publish_confirms():
    return {"return_value": publish_confirmed()}


def _publish_is_returned_unroutable():
    return {"return_value": publish_returned()}


def _publish_fails_on_a_closed_channel():
    return {"side_effect": _channel_is_closed()}


# What each settle surface sends, which method on the delivery it reaches,
# and how REPLAY's republish settles first. A client nack on the durable
# stream reaches the delivery as a reject; every DLQ return is a nack. The
# three REPLAY arms are its three settles: the ack-on-confirm, the
# origin-gone LEAVE, and the publish-failed LEAVE, whose publish error REPLAY
# swallows before the nack. The other surfaces never publish.
_SETTLE_SURFACES = {
    "ack": ("durable", "ack", _publish_confirms),
    "nack": ("durable", "reject", _publish_confirms),
    "discard": ("dlq", "ack", _publish_confirms),
    "leave": ("dlq", "nack", _publish_confirms),
    "replay_confirmed": ("dlq", "ack", _publish_confirms),
    "replay_origin_gone": ("dlq", "nack", _publish_is_returned_unroutable),
    "replay_publish_failed": ("dlq", "nack", _publish_fails_on_a_closed_channel),
}

_DLQ_ACTIONS = {
    "discard": ACTION.ACTION_DISCARD,
    "leave": ACTION.ACTION_LEAVE,
    "replay_confirmed": ACTION.ACTION_REPLAY,
    "replay_origin_gone": ACTION.ACTION_REPLAY,
    "replay_publish_failed": ACTION.ACTION_REPLAY,
}

_ALL_SETTLE_SURFACES = pytest.mark.parametrize("surface", list(_SETTLE_SURFACES))

# How each stream's cleanup hands an in-flight delivery back on a healthy
# channel, as (reject, nack) await counts: the durable stream requeues what
# its client held as failed, and the DLQ browse releases its dead letters.
_CLEANUP_RETURN = {"durable": (1, 0), "dlq": (0, 1)}


class _PendingReadRig:
    """
    A settle failing while the REAL consume loop waits on its next delivery.

    Runs the real servicer RPC (``ConsumeDurableEventsWithAcks`` or
    ``ManageDeadLetteredEvents``), the real ``consume_with_acks`` / ``browse``
    generator and its consume loop, the real ``merge`` and the real
    ``AckTracker``. Only the broker edge is doubled: the pool channel, the
    queue (:class:`PumpedQueue`) and the deliveries.

    The sequence is the one the channel-dead mark exists for. Three
    deliveries reach the client, so three are in flight; the loop goes back
    to waiting on the empty pump queue, which :class:`_PendingReadProbe`
    confirms; and only then does the client settle delivery 1, whose broker
    call raises what ``make_failure`` builds. The merge then cancels the
    loop's pending read, which runs the loop's ``finally`` and schedules its
    cleanup, before the error reaches anything above the merge.

    The cleanup outcome is captured when the rig's pool channel comes back,
    which is the cleanup's last step. Only a release of that channel counts:
    the patched ``return_channel`` is the process-wide connector's, so it
    also records the release another test's leaked consumer schedules from
    ``__del__`` when the garbage collector frees it during this run, and
    that release must neither end the wait early nor count as this
    stream's (see :mod:`tests.fixtures.pool_release`).

    Deliveries buffered but not yet read cannot exist here -- the read is
    pending only because the pump queue is empty -- so the buffered half of
    the cleanup is observed as its call to drain the pump queue
    (``_nack_prefetched_messages``, wrapped so it still runs) rather than as
    a nack on any delivery.
    """

    def __init__(self, mocker, surface, make_failure):
        self.kind, self.verb, publish_settles = _SETTLE_SURFACES[surface]
        self.surface = surface
        self.failure = make_failure()
        queue_name = (
            f"event-queue:{DEAD_CHANNEL_QUEUE_ID}"
            if self.kind == "durable"
            else settings.settings.dead_letter_queue_name
        )
        self.queue = PumpedQueue(queue_name)
        self.probe = _PendingReadProbe()
        self.deliveries = {}
        self.read_pending_at_failure = []
        self.responses = []
        self.client_error = None
        self._events_received = asyncio.Event()
        self._settle_go = asyncio.Event()
        self._released = asyncio.Event()

        self.channel = MagicMock()
        self.channel.set_qos = AsyncMock()
        self.channel.default_exchange.publish = AsyncMock(**publish_settles())
        mocker.patch.object(
            rabbitmq_connector,
            "get_channel_direct",
            new_callable=AsyncMock,
            return_value=self.channel,
        )

        async def _release(released_channel):
            if released_channel is self.channel:
                self._released.set()

        self.return_channel = mocker.patch.object(
            rabbitmq_connector,
            "return_channel",
            new_callable=AsyncMock,
            side_effect=_release,
        )
        mocker.patch.object(
            DurableQueueConsumer,
            "get_queue",
            new_callable=AsyncMock,
            return_value=self.queue,
        )
        mocker.patch.object(
            DeadLetterConsumer,
            "_get_dead_letter_queue",
            new_callable=AsyncMock,
            return_value=self.queue,
        )
        self.nack_prefetched = mocker.patch.object(
            RabbitMQBase,
            "_nack_prefetched_messages",
            new_callable=AsyncMock,
            wraps=RabbitMQBase._nack_prefetched_messages,
        )
        # The idle liveness poll must not fire: the point is that the settle
        # side detects the death before the event side's poll does.
        mocker.patch.object(
            RabbitMQBase,
            "_liveness_poll_timeout",
            return_value=IDLE_POLL_NEVER_FIRES_SECONDS,
        )

        next_message = ConsumerLiveness.__dict__["_next_message"].__func__
        probe = self.probe

        async def _observed_next_message(cls, messages_queue, *args, **kwargs):
            probe.instrument(messages_queue)
            return await next_message(cls, messages_queue, *args, **kwargs)

        mocker.patch.object(
            RabbitMQBase, "_next_message", classmethod(_observed_next_message)
        )

    @property
    def in_flight(self):
        return [self.deliveries[tag] for tag in _IN_FLIGHT_TAGS]

    def _delivery(self, tag):
        message = AsyncMock(spec=aio_pika.abc.AbstractIncomingMessage)
        message.delivery_tag = tag
        message.body = _PENDING_READ_EVENT_BODY
        message.headers = _pending_read_headers()
        if tag == _SETTLED_TAG:

            def _settle_fails(*_args, **_kwargs):
                self.read_pending_at_failure.append(self.probe.pending)
                raise self.failure

            getattr(message, self.verb).side_effect = _settle_fails
        self.deliveries[tag] = message
        return message

    async def _durable_requests(self):
        yield ConsumeDurableEventsWithAcksRequest(queue_id=DEAD_CHANNEL_QUEUE_ID)
        await self._settle_go.wait()
        if self.surface == "ack":
            yield ConsumeDurableEventsWithAcksRequest(ack_delivery_tags=[_SETTLED_TAG])
        else:
            yield ConsumeDurableEventsWithAcksRequest(nack_delivery_tags=[_SETTLED_TAG])
        # The client keeps its stream open; only the failure ends it.
        await asyncio.Event().wait()

    async def _dlq_requests(self):
        await self._settle_go.wait()
        yield ManageDeadLetteredEventsRequest(
            actions=[
                ManageDeadLetteredEventsRequest.ActionEntry(
                    delivery_tag=_SETTLED_TAG, action=_DLQ_ACTIONS[self.surface]
                )
            ]
        )
        await asyncio.Event().wait()

    async def _client(self, servicer, context):
        if self.kind == "durable":
            stream = servicer.ConsumeDurableEventsWithAcks(
                self._durable_requests(), context
            )
        else:
            stream = servicer.ManageDeadLetteredEvents(self._dlq_requests(), context)
        try:
            async for response in stream:
                self.responses.append(response)
                if len(self.responses) == 1 + len(_IN_FLIGHT_TAGS):
                    self._events_received.set()
        except Exception as exc:
            self.client_error = exc

    async def run(self, servicer, context):
        client = asyncio.ensure_future(self._client(servicer, context))
        await _within_deadline(
            self.queue.consuming.wait(), "the consume loop did not start consuming"
        )
        for tag in (_SETTLED_TAG, *_IN_FLIGHT_TAGS):
            await self.queue.deliver(self._delivery(tag))
        await _within_deadline(
            self._events_received.wait(),
            "the client did not receive every delivery",
        )
        await _within_deadline(
            self.probe.parked.wait(),
            "the consume loop did not go back to waiting on its next delivery",
        )
        self._settle_go.set()
        await _within_deadline(client, "the client stream did not end")
        await _within_deadline(
            self._released.wait(),
            "the consume loop's cleanup did not release the rig's pool channel",
        )
        return self


@pytest.fixture
def run_pending_read_rig(servicer, mock_context, mocker):
    async def _run(surface, make_failure):
        rig = _PendingReadRig(mocker, surface, make_failure)
        return await rig.run(servicer, mock_context)

    return _run


@pytest.fixture
def run_pending_read_rig_beside_a_foreign_release(servicer, mock_context, mocker):
    async def _run(surface, make_failure):
        rig = _PendingReadRig(mocker, surface, make_failure)
        # Lands before the stream's own cleanup: the loop has not even
        # started consuming yet.
        rig.foreign_channel = release_a_leaked_consumers_channel()
        return await rig.run(servicer, mock_context)

    return _run


class TestASettleSideChannelDeathNarrowsTheEventSideCleanup:
    """
    A settle that finds the channel dead narrows the cleanup of a consume
    loop that is still waiting on its next delivery (issue b.xr7).

    This is the order production reaches on the flagship ack-timeout kill:
    the client settles while the stream is idle, so the settle fails first
    and the consume loop is parked in ``_next_message``. The merge tears the
    loop down by cancelling that pending read, and the loop's cleanup is
    scheduled before the error reaches the servicer's
    ``_dead_channel_mapped``. The cleanup reads the verdict off the session
    tracker, so it narrows only if the tracker was marked at the failing
    settle itself. Unmarked, it takes the healthy-channel path: it sends a
    ``basic.cancel`` for a consumer the broker already dropped, hands the
    in-flight deliveries back and drains the buffered ones, whose tags all
    died with the channel.

    Nothing else marks the tracker -- ``_dead_channel_mapped`` only
    classifies the error for the client -- so the no-cancel, no-in-flight-
    return and no-drain assertions each fail without the mark at the
    settle. The tracker's drains re-read the flag themselves, but the drain
    of buffered deliveries runs on the cleanup's single read.
    """

    _make_failure = staticmethod(_channel_is_closed)

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_event_read_is_pending_when_the_settle_fails(
        self, run_pending_read_rig, surface
    ):
        # The precondition every other assertion here depends on. Without a
        # pending read there is nothing for the merge to cancel, so the
        # consume loop's cleanup would not race the error to the mark at all.
        rig = await run_pending_read_rig(surface, self._make_failure)

        assert rig.read_pending_at_failure == [True]

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_cleanup_sends_no_consumer_cancel(
        self, run_pending_read_rig, surface
    ):
        rig = await run_pending_read_rig(surface, self._make_failure)

        rig.queue.cancel.assert_not_awaited()

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_cleanup_hands_back_no_in_flight_delivery(
        self, run_pending_read_rig, surface
    ):
        # The broker requeued these when it closed the channel, and their
        # delivery tags died with it. Both methods are counted, so a durable
        # cleanup that rejected them is caught as surely as a DLQ one that
        # nacked them.
        rig = await run_pending_read_rig(surface, self._make_failure)

        assert [returns_by_method(message) for message in rig.in_flight] == [
            (0, 0),
            (0, 0),
        ]

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_cleanup_drains_no_prefetched_delivery(
        self, run_pending_read_rig, surface
    ):
        # Asserted on the call, not on a delivery: the pump queue is empty
        # whenever the read is pending. Unlike the tracker's drains, this
        # drain has no check of its own, so only the cleanup's read of the
        # verdict skips it.
        rig = await run_pending_read_rig(surface, self._make_failure)

        rig.nack_prefetched.assert_not_awaited()

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_pool_channel_is_released_exactly_once(
        self, run_pending_read_rig, surface
    ):
        # The narrowing must not also skip on_cleanup_complete, or every
        # incident would leak a pool channel.
        rig = await run_pending_read_rig(surface, self._make_failure)

        assert releases_of(rig.return_channel, rig.channel) == 1

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_client_receives_consumer_cancelled(
        self, run_pending_read_rig, surface
    ):
        rig = await run_pending_read_rig(surface, self._make_failure)

        assert isinstance(rig.client_error, ConsumerCancelledError)


class TestAnUnrelatedSettleFailureKeepsTheEventSideCleanupWhole:
    """
    The control arm for
    :class:`TestASettleSideChannelDeathNarrowsTheEventSideCleanup`: the same
    rig, with a settle failure that says nothing about the channel.

    The channel is still alive here, so the cleanup owes the broker the
    cancel, the returns and the drain of the buffered deliveries. These pin
    that the rig's cleanup is live -- that the assertions above observe a
    narrowing, not a cleanup that never ran or a rig that cannot see a
    cancel, a return or a drain.
    """

    _make_failure = staticmethod(_genuine_internal_bug)

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_event_read_is_pending_when_the_settle_fails(
        self, run_pending_read_rig, surface
    ):
        rig = await run_pending_read_rig(surface, self._make_failure)

        assert rig.read_pending_at_failure == [True]

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_cleanup_cancels_the_consumer(
        self, run_pending_read_rig, surface
    ):
        rig = await run_pending_read_rig(surface, self._make_failure)

        rig.queue.cancel.assert_awaited_once_with(PUMP_CONSUMER_TAG)

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_cleanup_hands_back_every_in_flight_delivery(
        self, run_pending_read_rig, surface
    ):
        # Each with its stream's method: a reject on the durable stream, so
        # the return spends the delivery limit, and a nack on the DLQ browse.
        rig = await run_pending_read_rig(surface, self._make_failure)

        expected = _CLEANUP_RETURN[rig.kind]
        assert [returns_by_method(message) for message in rig.in_flight] == [
            expected
        ] * 2

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_cleanup_drains_the_prefetched_deliveries(
        self, run_pending_read_rig, surface
    ):
        rig = await run_pending_read_rig(surface, self._make_failure)

        rig.nack_prefetched.assert_awaited_once()

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_pool_channel_is_released_exactly_once(
        self, run_pending_read_rig, surface
    ):
        rig = await run_pending_read_rig(surface, self._make_failure)

        assert releases_of(rig.return_channel, rig.channel) == 1

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_client_receives_the_failure_unmapped(
        self, run_pending_read_rig, surface
    ):
        rig = await run_pending_read_rig(surface, self._make_failure)

        assert rig.client_error is rig.failure


class TestAForeignPoolReleaseDuringAPendingReadRun:
    """
    A release of some other consumer's channel during a
    :class:`_PendingReadRig` run is not counted as the stream's (issue
    b.rtp).

    The CI flake this pins: a consumer another test leaked is freed by the
    garbage collector while the rig's loop runs, and its ``__del__``
    releases its own channel through the rig's patched ``return_channel``.
    Here that release is made to land on every run, before the stream's
    cleanup, so the exactly-once assertion fails if it counts every await
    on the mock.
    """

    _make_failure = staticmethod(_channel_is_closed)

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_foreign_release_reaches_the_rigs_mock(
        self, run_pending_read_rig_beside_a_foreign_release, surface
    ):
        # The precondition that makes the exactly-once assertion below mean
        # something: the foreign release did land on the rig's mock. Counted
        # on the foreign channel alone, like every release count, so another
        # leaked consumer freed during the run cannot throw it off.
        rig = await run_pending_read_rig_beside_a_foreign_release(
            surface, self._make_failure
        )

        assert releases_of(rig.return_channel, rig.foreign_channel) == 1

    @pytest.mark.asyncio
    @_ALL_SETTLE_SURFACES
    async def test_the_pool_channel_is_released_exactly_once(
        self, run_pending_read_rig_beside_a_foreign_release, surface
    ):
        rig = await run_pending_read_rig_beside_a_foreign_release(
            surface, self._make_failure
        )

        assert releases_of(rig.return_channel, rig.channel) == 1
