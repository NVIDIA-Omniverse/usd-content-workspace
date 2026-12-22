# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.rabbitmq_base.samples import (
    AUTHORIZED_BODY,
    FAILING_BODY,
    FAILING_MESSAGE,
    UNPARSEABLE_BODY,
    MockAckableMessage,
    error_ending_the_stream,
    refusal_skip_ack_fails,
)
from tests.fixtures.consumer_liveness import expect_cleanup
from tests.fixtures.dead_channel import dead_channel_failures, unrelated_failures
from tests.fixtures.broker_returns import returns_of

# ---------------------------------------------------------------------------
# A dead channel found by one of the consume loop's OWN broker operations
# (issue b.7yv)
#
# The loops settle some deliveries themselves. This module covers the
# per-delivery ones: the skip-ack of a delivery the authorization check
# denies, the skip-ack of a delivery whose body cannot be parsed, and the nack
# of one whose authorization check raised. The delayed-ack loop's flush of
# aged deliveries and the nack of a delivery dequeued as the pod shuts down
# are covered in ``test_settle_on_a_dead_channel.py``. Each goes to the
# consumer's own channel, so a dead-channel error from one of them is direct
# evidence that the consumer's incarnation is gone -- the same verdict the
# idle liveness poll reaches, and it must narrow the cleanup the same way.
# ---------------------------------------------------------------------------


def _authorization_failure_nack_fails(failing, failure):
    """
    The authorization check raises for ``failing``, and the nack the
    authorization-failure branch sends for it raises.

    :returns: The authorization check to hand the loop.
    """
    failing.nack.side_effect = failure

    async def _authz(message):
        if message == FAILING_MESSAGE:
            raise PermissionError("the authorization check failed")
        return True

    return _authz


def _unparseable_body_skip_ack_fails(failing, failure):
    """
    ``failing`` carries a body that is not JSON, and the skip-ack the parse
    guard sends for it raises.

    :returns: The authorization check to hand the loop, which allows every
        delivery it is asked about; ``failing`` never reaches it.
    """
    failing.body = UNPARSEABLE_BODY
    failing.ack.side_effect = failure

    async def _authz(_message):
        return True

    return _authz


_OWN_OPERATION_SITES = {
    "refusal skip-ack": refusal_skip_ack_fails,
    "unparseable-body skip-ack": _unparseable_body_skip_ack_fails,
    "authorization-failure nack": _authorization_failure_nack_fails,
}


@pytest.fixture(params=list(_OWN_OPERATION_SITES))
def own_operation_site(request):
    """Each own broker operation both durable loops reach per delivery."""
    return _OWN_OPERATION_SITES[request.param]


@pytest_asyncio.fixture
async def own_operation_failure(
    pump_boundary,
    cancellable_queue,
    consume_loop,
    own_operation_site,
    quiet_liveness_poll,
    background_tasks,
):
    """
    Run a live stream until one of the loop's own broker operations fails.

    One delivery is yielded and stays outstanding, the next is the one
    whose broker operation raises, and a third stays buffered behind it.
    The outstanding and buffered deliveries are what keep the cleanup
    assertions from being vacuous: a cleanup on a healthy channel owes
    the first a reject, since the client held it, and the second a drain.

    :returns: A callable taking the injected failure and returning what the
        stream did with it, once the cleanup task has finished.
    """

    async def _run(failure):
        outstanding = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=1)
        failing = MockAckableMessage(FAILING_BODY, delivery_tag=2)
        buffered = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=3)
        authz_check = own_operation_site(failing, failure)
        on_cleanup = AsyncMock()
        generator = consume_loop(
            cancellable_queue, authz_check, on_cleanup_complete=on_cleanup
        )
        for message in (outstanding, failing, buffered):
            pump_boundary.put_nowait(message)

        await anext(generator)
        error = await error_ending_the_stream(generator)
        await expect_cleanup(background_tasks)

        return SimpleNamespace(
            error=error,
            failure=failure,
            outstanding=outstanding,
            on_cleanup=on_cleanup,
        )

    return _run


@pytest.mark.asyncio
class TestConsumeLoopOwnOperationOnADeadChannel:
    """
    A refusal skip-ack, an unparseable-body skip-ack or an
    authorization-failure nack that finds the channel dead ends the stream
    as consumer loss, in both durable loops.

    The stream ends with the same reconnect guidance as every other
    dead-channel path, and the cleanup narrows to what can still do
    something: no cancel for a consumer the broker already dropped, no
    returns for deliveries it already requeued, and the channel still
    released.
    """

    @dead_channel_failures
    async def test_the_stream_ends_with_a_reconnect_signal(
        self, own_operation_failure, make_failure
    ):
        stream = await own_operation_failure(make_failure())

        assert isinstance(stream.error, ConsumerCancelledError)

    @dead_channel_failures
    async def test_the_error_records_the_channel_as_closed(
        self, own_operation_failure, make_failure
    ):
        stream = await own_operation_failure(make_failure())

        assert getattr(stream.error, "channel_closed", None) is True

    @dead_channel_failures
    async def test_the_error_is_chained_to_the_dead_channel_error(
        self, own_operation_failure, make_failure
    ):
        # The broker's own reason stays in the logged traceback.
        stream = await own_operation_failure(make_failure())

        assert stream.error.__cause__ is stream.failure

    @dead_channel_failures
    async def test_cleanup_skips_the_consumer_cancel(
        self, own_operation_failure, make_failure
    ):
        await own_operation_failure(make_failure())

        RabbitMQBase._cancel_queue_consumer.assert_not_awaited()

    @dead_channel_failures
    async def test_cleanup_skips_the_outstanding_return(
        self, own_operation_failure, make_failure
    ):
        # Both methods are counted: the healthy cleanup returns this delivery
        # with a reject, so a nack count alone would pass vacuously.
        stream = await own_operation_failure(make_failure())

        assert returns_of(stream.outstanding) == 0

    @dead_channel_failures
    async def test_cleanup_skips_the_prefetched_nacks(
        self, own_operation_failure, make_failure
    ):
        await own_operation_failure(make_failure())

        RabbitMQBase._nack_prefetched_messages.assert_not_awaited()

    @dead_channel_failures
    async def test_cleanup_still_releases_the_channel(
        self, own_operation_failure, make_failure
    ):
        stream = await own_operation_failure(make_failure())

        stream.on_cleanup.assert_awaited_once()


@pytest.mark.asyncio
class TestConsumeLoopOwnOperationFailingForAnotherReason:
    """
    The control arms: the same sites failing with an error that says
    nothing about the channel keep the healthy channel's handling.

    The channel is still alive here, so the error surfaces as itself and
    the cleanup owes the broker the cancel and the returns. The builtin
    ``ConnectionError`` arm pins that only aiormq's closed-connection
    family counts, not its base class. On the two skip-ack sites, a cancel
    and a drain of exactly one each also pin that the failed skip-ack does
    not run the authorization-failure branch as well, which would send both
    a second time.
    """

    @unrelated_failures
    async def test_the_failure_propagates_as_itself(
        self, own_operation_failure, make_failure
    ):
        stream = await own_operation_failure(make_failure())

        assert stream.error is stream.failure

    @unrelated_failures
    async def test_cleanup_cancels_the_consumer(
        self, own_operation_failure, make_failure
    ):
        await own_operation_failure(make_failure())

        RabbitMQBase._cancel_queue_consumer.assert_awaited_once()

    @unrelated_failures
    async def test_cleanup_requeues_the_outstanding_delivery(
        self, own_operation_failure, make_failure
    ):
        stream = await own_operation_failure(make_failure())

        stream.outstanding.reject.assert_awaited_once_with(requeue=True)

    @unrelated_failures
    async def test_cleanup_drains_the_prefetched_deliveries(
        self, own_operation_failure, make_failure
    ):
        await own_operation_failure(make_failure())

        RabbitMQBase._nack_prefetched_messages.assert_awaited_once()

    @unrelated_failures
    async def test_cleanup_still_releases_the_channel(
        self, own_operation_failure, make_failure
    ):
        stream = await own_operation_failure(make_failure())

        stream.on_cleanup.assert_awaited_once()
