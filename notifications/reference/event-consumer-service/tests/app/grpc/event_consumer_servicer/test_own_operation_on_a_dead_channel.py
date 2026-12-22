# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
A consume loop's own broker operation on a dead channel ends every consume RPC
with the reconnect guidance, and a foreign release during that run is not
counted as the stream's.
"""

import asyncio

import pytest

from app.lib.rabbitmq import NonDurableQueueConsumer
from notification_common.errors.error_details import ErrorDetails
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeDurableEventsRequest,
    ConsumeDurableEventsWithAcksRequest,
)
from tests.app.grpc.event_consumer_servicer.rpcs import (
    non_durable_stream_requests,
    release_a_leaked_consumers_channel,
)
from tests.fixtures.own_operation_dead_channel import (
    DURABLE_QUEUE_ID as OWN_OPERATION_QUEUE_ID,
    RECONNECT_GUIDANCE,
    OwnOperationDeadChannelRig,
)
from tests.fixtures.pool_release import releases_of

# The non-durable queue the own-operation rig consumes from. Its broker
# name embeds it, as production's does.
_OWN_OPERATION_NON_DURABLE_QUEUE_ID = "non-durable-whose-channel-dies"


async def _durable_acks_stream_requests():
    """Open a durable-with-acks stream and keep it open, settling nothing."""
    yield ConsumeDurableEventsWithAcksRequest(queue_id=OWN_OPERATION_QUEUE_ID)
    await asyncio.Event().wait()


def _open_consume_durable_events_stream(servicer, context, _rig, _mocker):
    return servicer.ConsumeDurableEvents(
        ConsumeDurableEventsRequest(queue_id=OWN_OPERATION_QUEUE_ID), context
    )


def _open_consume_durable_events_with_acks_stream(servicer, context, _rig, _mocker):
    return servicer.ConsumeDurableEventsWithAcks(
        _durable_acks_stream_requests(), context
    )


def _open_consume_non_durable_events_stream(servicer, context, rig, mocker):
    # A REAL consumer over the rig's queue and pool channel, so its consume()
    # runs the real delayed-ack loop and its cleanup_channel() the real
    # release of the channel the rig's release assertion counts.
    consumer = NonDurableQueueConsumer(
        rig.queue, _OWN_OPERATION_NON_DURABLE_QUEUE_ID, rig.channel
    )
    mocker.patch.object(NonDurableQueueConsumer, "get_instance", return_value=consumer)
    return servicer.ConsumeNonDurableEvents(non_durable_stream_requests(), context)


# Each consume RPC, with the broker name of the queue its stream reads.
_OWN_OPERATION_SURFACES = {
    "ConsumeDurableEvents": (
        _open_consume_durable_events_stream,
        f"event-queue:{OWN_OPERATION_QUEUE_ID}",
    ),
    "ConsumeDurableEventsWithAcks": (
        _open_consume_durable_events_with_acks_stream,
        f"event-queue:{OWN_OPERATION_QUEUE_ID}",
    ),
    "ConsumeNonDurableEvents": (
        _open_consume_non_durable_events_stream,
        f"event-queue:{_OWN_OPERATION_NON_DURABLE_QUEUE_ID}:nd",
    ),
}


async def _error_the_client_receives(stream):
    """
    Read ``stream`` to its end and return the error that ended it, or None.

    Captured rather than raised so the rig can still wait for the consume
    loop's cleanup before the test asserts on it.
    """
    try:
        async for _response in stream:
            pass
    except Exception as exc:  # what the exception interceptor would send
        return exc
    return None


@pytest.fixture(params=list(_OWN_OPERATION_SURFACES))
def run_own_operation_rig(request, servicer, mock_context, mocker):
    async def _run(beside_a_foreign_release=False):
        open_stream, queue_name = _OWN_OPERATION_SURFACES[request.param]
        rig = OwnOperationDeadChannelRig(mocker, queue_name)
        foreign_channel = None
        if beside_a_foreign_release:
            foreign_channel = release_a_leaked_consumers_channel()
        stream = open_stream(servicer, mock_context, rig, mocker)
        result = await rig.run(_error_the_client_receives(stream))
        result.foreign_channel = foreign_channel
        return result

    return _run


class TestAConsumeLoopOwnOperationOnADeadChannelThroughTheServicer:
    """
    A consume loop whose own skip-ack finds the channel dead ends every
    consume RPC with the reconnect guidance and a narrowed cleanup
    (issue b.7yv).

    The rig (``tests/fixtures/own_operation_dead_channel.py``) runs the real
    RPC, consumer and consume loop: two deliveries reach the client and stay
    outstanding, then the loop acks a delivery the authorization check
    denies, against a channel the broker has just killed, with a fourth
    buffered behind it. The cleanup must not send a ``basic.cancel`` for a
    consumer the broker already dropped, nor nack deliveries it already
    requeued, and must still release the channel.

    The no-cancel assertion is what tells the fix apart on all three RPCs.
    The client-text assertion does so only on ``ConsumeDurableEvents``: on
    the two merge-wrapped streams the servicer's ``_dead_channel_mapped``
    already turned the raw channel error into the same text.
    """

    @pytest.mark.asyncio
    async def test_the_client_receives_the_reconnect_guidance(
        self, run_own_operation_rig
    ):
        result = await run_own_operation_rig()

        assert ErrorDetails(result.seen).message == RECONNECT_GUIDANCE

    @pytest.mark.asyncio
    async def test_no_consumer_cancel_is_sent(self, run_own_operation_rig):
        result = await run_own_operation_rig()

        result.cancel.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_outstanding_delivery_is_handed_back(self, run_own_operation_rig):
        result = await run_own_operation_rig()

        assert result.outstanding_returns == [0, 0]

    @pytest.mark.asyncio
    async def test_no_buffered_delivery_is_handed_back(self, run_own_operation_rig):
        result = await run_own_operation_rig()

        assert result.buffered_returns == 0

    @pytest.mark.asyncio
    async def test_the_pool_channel_is_released_exactly_once(
        self, run_own_operation_rig
    ):
        result = await run_own_operation_rig()

        assert releases_of(result.return_channel, result.channel) == 1


class TestAForeignPoolReleaseDuringAnOwnOperationRun:
    """
    A release of some other consumer's channel during an
    :class:`OwnOperationDeadChannelRig` run through the servicer is not
    counted as the stream's (issue b.rtp).

    The flake this pins first showed on ``ConsumeNonDurableEvents``: a
    consumer another test leaked is freed by the garbage collector while
    the rig's loop runs, and its ``__del__`` releases its own channel
    through the rig's patched ``return_channel``. Here that release is made
    to land on every run, so the exactly-once assertion fails if it counts
    every await on the mock.
    """

    @pytest.mark.asyncio
    async def test_the_foreign_release_reaches_the_rigs_mock(
        self, run_own_operation_rig
    ):
        # The precondition that makes the exactly-once assertion below mean
        # something: the foreign release did land on the rig's mock. Counted
        # on the foreign channel alone, like every release count, so another
        # leaked consumer freed during the run cannot throw it off.
        result = await run_own_operation_rig(beside_a_foreign_release=True)

        assert releases_of(result.return_channel, result.foreign_channel) == 1

    @pytest.mark.asyncio
    async def test_the_pool_channel_is_released_exactly_once(
        self, run_own_operation_rig
    ):
        result = await run_own_operation_rig(beside_a_foreign_release=True)

        assert releases_of(result.return_channel, result.channel) == 1
