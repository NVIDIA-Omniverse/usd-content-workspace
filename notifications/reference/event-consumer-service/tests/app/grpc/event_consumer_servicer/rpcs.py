# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Stand-ins, request streams and per-RPC drivers shared by the servicer test
modules. pytest does not collect this module.
"""

import asyncio

import aio_pika
import pytest
from unittest.mock import MagicMock

from app.lib.permissions import permissions
from app.lib.rabbitmq import DurableQueueConsumer, NonDurableQueueConsumer
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeDurableEventsRequest,
    ConsumeDurableEventsWithAcksRequest,
    ConsumeNonDurableEventsRequest,
    CreateDurableQueueRequest,
    DeleteDurableQueueRequest,
    FilterGroup as ProtoFilterGroup,
    ManageDeadLetteredEventsRequest,
    ManageDeadLetteredEventsResponse,
    ResourceFilter as ProtoResourceFilter,
    UpdateDurableQueueRequest,
)
from tests.fixtures.reconnect_token import RECONNECT_TOKEN

OUTCOME = ManageDeadLetteredEventsResponse.ActionOutcome.Outcome
ACTION = ManageDeadLetteredEventsRequest.Action


async def empty_async_iterator():
    """An async iterator that yields nothing, simulating a client that
    opens a bidirectional stream but sends zero messages."""
    return
    yield  # pragma: no cover – makes this a valid async generator


DEAD_CHANNEL_QUEUE_ID = "queue-with-a-dead-channel"


async def idle_event_generator():
    """
    The event side of the merge, ending immediately without yielding.

    The channel-death arms that use it need the settle side to be the source of
    the exception, so the event side contributes nothing. That pins the
    client-facing classification and the end state of the tracker mark, but
    NOT the race the mark exists for: this generator has finished before
    the settle fails, so there is no pending event read for the merge to
    cancel and no consume-loop cleanup to read the mark. That race -- a
    settle failing while the real consume loop waits on its next delivery --
    is pinned by ``TestASettleSideChannelDeathNarrowsTheEventSideCleanup`` in
    ``test_pending_read_cleanup``.
    """
    return
    yield  # pragma: no cover - makes this a valid async generator


def release_a_leaked_consumers_channel():
    """
    Do to a leaked consumer what the garbage collector does when it frees
    one while the calling test's loop is running (issue b.rtp).

    The consumer holds a channel of its own, as one an earlier test built
    and never cleaned up does. Its ``__del__`` schedules its real
    ``cleanup_channel()``, which awaits the process-wide connector's
    ``return_channel`` -- by now the rig's mock -- with that foreign
    channel, at the first point the loop yields. Called explicitly so the
    release is scheduled whatever else holds the consumer. Left alone,
    CPython would also free it when this function returns and schedule the
    same release; after the explicit call, the scheduled task keeps the
    consumer alive until ``cleanup_channel()`` has cleared ``channel``, so
    its later ``__del__`` is a no-op. Must be called after the rig has
    patched ``return_channel`` and from inside the running loop.

    :returns: The leaked consumer's channel, so a test can count its
        releases on their own.
    """
    foreign_channel = MagicMock()
    leaked = NonDurableQueueConsumer(
        MagicMock(), "leaked-by-another-test", foreign_channel
    )
    leaked.__del__()
    return foreign_channel


async def non_durable_stream_requests():
    """Open a non-durable stream and keep it open, updating nothing."""
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("asset.updated")]
    )
    await asyncio.Event().wait()


NON_DURABLE_QUEUE_ID = "non-durable-with-a-dead-channel"

# The broker spelling of a non-durable queue: the durable spelling plus
# the `:nd` suffix _queue_name appends. This is what the servicer hands to
# ConsumerCancelledError -- which redacts it, because the id inside it is
# the client's reconnect token.
NON_DURABLE_BROKER_QUEUE_NAME = f"event-queue:{NON_DURABLE_QUEUE_ID}:nd"


async def non_durable_events(failure, events=()):
    """
    The event side of the non-durable merge.

    With ``failure=None`` and no ``events`` it ends immediately without
    yielding, so the filter-update side is the source of the exception --
    the real race the mapping exists for, where a rebind fails on the dead
    channel while the event side is still idle, before its next liveness
    poll. With a ``failure`` it raises instead, standing in for the
    liveness poll winning that race and producing its own typed error.

    ``events`` are ``EventMessage`` objects yielded first, in order, for
    the tests that need a real event response off this half of the merge.
    """
    for event in events:
        yield event

    if failure is not None:
        raise failure


def filter_update_rig(
    mocker,
    update_failure=None,
    event_failure=None,
    update_result=True,
    connect_time_update_changed=None,
    events=(),
):
    """
    Patch ``NonDurableQueueConsumer.get_instance`` so the stream runs
    against a consumer whose ``update_queue`` fails with
    ``update_failure`` and whose ``consume`` fails with ``event_failure``.

    A REAL ``NonDurableQueueConsumer`` is used so ``consumer.queue.name``
    -- the broker name the servicer reads for the error -- is reached the
    way production reaches it, and so ``cleanup_channel`` stays the real
    method (a no-op here: the suite's connector holds no pools). Only the
    three broker-touching members are replaced. Passing neither failure
    gives the healthy control arm.

    ``update_result`` is what the stand-in ``update_queue`` returns when it
    does not fail -- the "did this update change the queue's bindings?"
    verdict the servicer turns into ``filter_update_ack.unchanged``. It is
    ignored when ``update_failure`` is given, because a ``side_effect``
    that raises never reaches the return value. Pass a list to give a
    different verdict to each successive update.

    ``connect_time_update_changed`` is what ``get_instance`` would have
    recorded for the connect the stream arrived with, and has to be paired
    with the request stream the test drives, because production derives it
    from that request's shape:

    * ``True`` -- a fresh connect (``get_instance`` created the queue and
      bound the set the request named), or a reconnect whose connect-time
      update rebound the queue.
    * ``False`` -- a reconnect whose connect-time update named two equal
      sets, so no bind or unbind call was issued.
    * ``None`` -- a token-only reattach, which named no set at all. This is
      the DEFAULT because every stream in
      ``TestConsumeNonDurableEventsFilterUpdateAcknowledgement`` opens that
      way, which is what leaves each acknowledgement it collects
      attributable to a mid-stream update. A test that drives a fresh
      connect and reads the opening response must pass ``True``, or the
      servicer emits no opening acknowledgement and the assertion reads
      proto3 defaults off an unset submessage. Tests that assert only on an
      exception never observe the value.

    ``events`` are handed to ``non_durable_events``.
    """
    queue = MagicMock(spec=aio_pika.abc.AbstractQueue)
    queue.name = NON_DURABLE_BROKER_QUEUE_NAME
    consumer = NonDurableQueueConsumer(queue, NON_DURABLE_QUEUE_ID, None)
    # The channel through mocker, so its teardown puts the constructor's
    # None back: a consumer left holding one would, once the garbage
    # collector freed it while a later test's loop ran, release it from
    # ``__del__`` through that test's patched ``return_channel``.
    mocker.patch.object(consumer, "channel", MagicMock())
    consumer.connect_time_update_changed = connect_time_update_changed

    mocker.patch.object(
        consumer,
        "consume",
        side_effect=lambda: non_durable_events(event_failure, events),
    )
    if update_failure is not None:
        update_side_effect = update_failure
    elif isinstance(update_result, list):
        update_side_effect = update_result
    else:
        update_side_effect = None

    update_queue = mocker.patch.object(
        consumer,
        "update_queue",
        side_effect=update_side_effect,
        return_value=update_result,
    )
    cleanup_channel = mocker.patch.object(
        consumer, "cleanup_channel", side_effect=consumer.cleanup_channel
    )
    mocker.patch.object(NonDurableQueueConsumer, "get_instance", return_value=consumer)
    return update_queue, cleanup_channel


#: The resource id every filter group ``proto_filter_group`` builds carries --
#: a client's folder path, which is exactly what the acknowledgement log line
#: must not write down. Shared by the factory and the log-hygiene assertions
#: that look for it, so an assertion cannot go on passing against a literal
#: the factory no longer produces.
FILTER_RESOURCE_ID = "/a/b/c/"


def proto_filter_group(event_type):
    return ProtoFilterGroup(
        event_type=event_type,
        filters=[
            ProtoResourceFilter(
                filter_type=ProtoResourceFilter.FilterType.FILTER_TYPE_EQ,
                resource_id=FILTER_RESOURCE_ID,
            ),
        ],
    )


# Every authenticated RPC on this service, each paired with two callables:
#
#   ``install_downstream(mocker)`` stubs everything the RPC does AFTER the
#   authentication step and returns the one stub that stands for "the RPC
#   did its work" -- the broker-touching call the caller came for.
#
#   ``drive(servicer, context)`` runs the RPC to its normal outcome.
#
# The split is what makes the ordering assertion real. A driver that merely
# ran to completion would keep passing with ``await authenticate()`` moved
# to the bottom of the method, because nothing would record that the work
# had already happened. Asserting the returned stub was never called pins
# authentication ahead of the work uniformly, for every RPC in the table.
#
# The five drivers whose RPC takes a client-supplied queue_id accept one, so
# the same table serves the queue-id validation tests in ``test_rpc_validation``.

#: An id that passes QUEUE_ID_PATTERN, so nothing but the step under test
#: can stop a driver short.
VALID_QUEUE_ID = "q"


def _install_consume_durable_events(mocker):
    # ``validate_consume_durable_request`` is deliberately left real: the
    # driver passes a well-formed queue_id, so the only thing that can stop
    # the RPC short of ``consume`` is the authentication step under test.
    return mocker.patch.object(
        DurableQueueConsumer,
        "consume",
        side_effect=lambda _qid: idle_event_generator(),
    )


async def _drive_consume_durable_events(servicer, context, queue_id=VALID_QUEUE_ID):
    return [
        r
        async for r in servicer.ConsumeDurableEvents(
            ConsumeDurableEventsRequest(queue_id=queue_id), context
        )
    ]


async def _open_durable_acks_stream(queue_id):
    """A client stream that opens a queue and then sends nothing more."""
    yield ConsumeDurableEventsWithAcksRequest(queue_id=queue_id)


def _install_consume_durable_events_with_acks(mocker):
    async def _consume_with_acks(_queue_id):
        return idle_event_generator(), AckTracker()

    return mocker.patch.object(
        DurableQueueConsumer, "consume_with_acks", side_effect=_consume_with_acks
    )


async def _drive_consume_durable_events_with_acks(
    servicer, context, queue_id=VALID_QUEUE_ID
):
    # A request stream carrying one real request, not an empty one: the RPC
    # has to get past ``anext`` to reach the work whose absence is asserted.
    return [
        r
        async for r in servicer.ConsumeDurableEventsWithAcks(
            _open_durable_acks_stream(queue_id), context
        )
    ]


async def _open_non_durable_stream(reconnect_token=""):
    """A client stream that opens a stream and then sends nothing more."""
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("e1")],
        reconnect_token=reconnect_token,
    )


def install_consume_non_durable_events(mocker):
    filter_update_rig(mocker)

    # ``filter_update_rig`` patched this; hand it back as the sentinel,
    # since checking out the consumer is the first thing the stream does
    # once the token is accepted.
    return NonDurableQueueConsumer.get_instance


async def drive_consume_non_durable_events(servicer, context, reconnect_token=""):
    return [
        r
        async for r in servicer.ConsumeNonDurableEvents(
            _open_non_durable_stream(reconnect_token), context
        )
    ]


def install_manage_dead_lettered_events(mocker):
    mocker.patch.object(permissions, "raise_if_cant_inspect_and_replay_all_dlq")

    async def _browse():
        return idle_event_generator(), AckTracker(), MagicMock()

    return mocker.patch.object(DeadLetterConsumer, "browse", side_effect=_browse)


async def drive_manage_dead_lettered_events(servicer, context):
    return [
        r
        async for r in servicer.ManageDeadLetteredEvents(
            empty_async_iterator(), context
        )
    ]


def install_create_durable_queue(mocker):
    return mocker.patch.object(
        DurableQueueConsumer, "create_queue", return_value=("q", True)
    )


async def _drive_create_durable_queue(servicer, context, queue_id=VALID_QUEUE_ID):
    return await servicer.CreateDurableQueue(
        CreateDurableQueueRequest(queue_id=queue_id), context
    )


def install_delete_durable_queue(mocker):
    return mocker.patch.object(DurableQueueConsumer, "delete_queue")


async def drive_delete_durable_queue(servicer, context, queue_id=VALID_QUEUE_ID):
    return await servicer.DeleteDurableQueue(
        DeleteDurableQueueRequest(queue_id=queue_id), context
    )


def install_update_durable_queue(mocker):
    return mocker.patch.object(DurableQueueConsumer, "update_queue")


async def _drive_update_durable_queue(servicer, context, queue_id=VALID_QUEUE_ID):
    return await servicer.UpdateDurableQueue(
        UpdateDurableQueueRequest(queue_id=queue_id), context
    )


RPCS = {
    "ConsumeDurableEvents": (
        _install_consume_durable_events,
        _drive_consume_durable_events,
    ),
    "ConsumeDurableEventsWithAcks": (
        _install_consume_durable_events_with_acks,
        _drive_consume_durable_events_with_acks,
    ),
    "ConsumeNonDurableEvents": (
        install_consume_non_durable_events,
        drive_consume_non_durable_events,
    ),
    "ManageDeadLetteredEvents": (
        install_manage_dead_lettered_events,
        drive_manage_dead_lettered_events,
    ),
    "CreateDurableQueue": (
        install_create_durable_queue,
        _drive_create_durable_queue,
    ),
    "DeleteDurableQueue": (
        install_delete_durable_queue,
        drive_delete_durable_queue,
    ),
    "UpdateDurableQueue": (
        install_update_durable_queue,
        _drive_update_durable_queue,
    ),
}

AUTHENTICATED_RPCS = [pytest.param(rpc, id=name) for name, rpc in RPCS.items()]

# Every RPC that takes a client-supplied queue_id. The two that do not are
# ConsumeNonDurableEvents (its id is the reconnect token, bounded by its own
# validator) and ManageDeadLetteredEvents (the DLQ name is a server setting).
# Listed by name rather than filtered, so adding a queue_id to a new RPC is a
# deliberate edit here and not a silent omission.
QUEUE_ID_VALIDATING_RPCS = [
    pytest.param(RPCS[name], id=name)
    for name in (
        "ConsumeDurableEvents",
        "ConsumeDurableEventsWithAcks",
        "CreateDurableQueue",
        "DeleteDurableQueue",
        "UpdateDurableQueue",
    )
]

# The subset of the above that stamps the queue_id on the current span. The
# three CRUD RPCs never call ``add_current_span_attributes`` at all, so a
# "never reaches a span attribute" assertion passes trivially for them; only
# these two can show that validation is what keeps a malformed id off the
# span. Listed by name for the same reason as the table above.
SPAN_STAMPING_QUEUE_ID_RPCS = [
    pytest.param(RPCS[name], id=name)
    for name in ("ConsumeDurableEvents", "ConsumeDurableEventsWithAcks")
]


class _RecordingRequestStream:
    """
    A client request stream that counts how many times it is advanced.

    ``empty_async_iterator`` cannot answer "did the RPC read from the
    client before it refused?" -- an untouched iterator and an exhausted one
    look identical from the outside. This one records every ``__anext__``.
    """

    def __init__(self, *requests):
        self._requests = iter(requests)
        self.reads = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        self.reads += 1

        try:
            return next(self._requests)
        except StopIteration:
            raise StopAsyncIteration from None


def _open_consume_durable_events(servicer, context):
    # The one streaming RPC whose request is unary, so there is no client
    # stream to record -- hence the None second element.
    response_stream = servicer.ConsumeDurableEvents(
        ConsumeDurableEventsRequest(queue_id=VALID_QUEUE_ID), context
    )
    return response_stream, None


def _open_consume_durable_events_with_acks(servicer, context):
    # Seeded with a well-formed first request, so a build that read the
    # client before refusing would get a real request back and carry on --
    # the drift these tests have to catch, rather than an empty stream
    # ending the RPC for an unrelated reason.
    requests = _RecordingRequestStream(
        ConsumeDurableEventsWithAcksRequest(queue_id=VALID_QUEUE_ID)
    )
    return servicer.ConsumeDurableEventsWithAcks(requests, context), requests


def open_consume_non_durable_events(servicer, context):
    requests = _RecordingRequestStream(
        ConsumeNonDurableEventsRequest(filter_groups=[proto_filter_group("e1")])
    )
    return servicer.ConsumeNonDurableEvents(requests, context), requests


def _open_manage_dead_lettered_events(servicer, context):
    # Seeded with no action: this RPC reads its client stream only from
    # inside the merge, and what is asserted is that the read never happens
    # at all, not what it would have returned.
    requests = _RecordingRequestStream()
    return servicer.ManageDeadLetteredEvents(requests, context), requests


# The four RPCs of ``RPCS`` that answer with a stream, each paired with an
# opener that hands back its response stream UNSTARTED. Named one by one for
# the same reason as the tables above: adding a streaming RPC is a deliberate
# edit here, not a silent omission.
STREAM_OPENERS = {
    "ConsumeDurableEvents": _open_consume_durable_events,
    "ConsumeDurableEventsWithAcks": _open_consume_durable_events_with_acks,
    "ConsumeNonDurableEvents": open_consume_non_durable_events,
    "ManageDeadLetteredEvents": _open_manage_dead_lettered_events,
}

# Additive to ``AUTHENTICATED_RPCS``, which stays seven wide: the three CRUD
# RPCs are left out here because they answer with a single message and their
# routes do not retry resource-exhausted.
#
# The install half of each ``RPCS`` entry is reused; the drive half is not.
# Those helpers collect inside a list comprehension, so a response yielded
# ahead of the refusal dies with the exception that ends the comprehension,
# leaving nothing to assert on.
STREAMING_RPCS = [
    pytest.param(RPCS[name][0], STREAM_OPENERS[name], id=name)
    for name in STREAM_OPENERS
]

# The subset that reads a client request stream -- the only place the "read
# nothing before refusing" half of the contract is observable. Listed by name
# rather than filtered, for the reason given above, and pinned against the
# servicer's own signatures by ``test_every_request_streaming_rpc_is_pinned``.
REQUEST_STREAMING_RPCS = [
    pytest.param(RPCS[name][0], STREAM_OPENERS[name], id=name)
    for name in (
        "ConsumeDurableEventsWithAcks",
        "ConsumeNonDurableEvents",
        "ManageDeadLetteredEvents",
    )
]


#: The reconnect token a client presents to reattach to its non-durable
#: queue. It is that queue's identifier -- an *authorized* principal that
#: obtains it could attach to the same stream and take a share of its
#: events -- so every assertion that guards it looks for it by name.
SECRET_RECONNECT_TOKEN = RECONNECT_TOKEN
