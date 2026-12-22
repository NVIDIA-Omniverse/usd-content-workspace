# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
ConsumeNonDurableEvents: the proxy classification its admission receives, how it
builds its consumer, and how it ends when the client sends nothing or cancels
while that consumer starts.
"""

import asyncio
from types import SimpleNamespace

import aio_pika
import pytest
import pytest_asyncio
from unittest.mock import AsyncMock, MagicMock

from app.grpc.event_consumer_servicer import (
    EventConsumerServicer,
)
from app.lib.rabbitmq import NonDurableQueueConsumer, capacity_guard
from app.lib.rabbitmq.rabbitmq_base import rabbitmq_connector
from tests.app.grpc.event_consumer_servicer.rpcs import (
    empty_async_iterator,
    non_durable_stream_requests,
)
from tests.fixtures.consumer_liveness import PUMP_CONSUMER_TAG
from tests.fixtures.gated_consume import (
    GatedPumpedQueue,
    end_task,
    settle_reclaims,
    within_deadline,
)
from tests.fixtures.pool_release import releases_of


class TestIsProxied:
    """
    _is_proxied classifies a stream on exactly one bit: the X-Via-Proxy
    request stamp (SDD SR-3.7). Stamped means the stream arrived through
    the per-request load-balanced proxy path, so a retry can land on
    another pod -- re-routable, sheddable below the memory cap. Unstamped
    means the stream is pinned to this pod and only the cap may refuse it.
    """

    def test_returns_false_when_no_metadata(self, servicer, mock_context):
        # The fixture's default: no headers at all. A stream that carries
        # no stamp is pinned.
        result = servicer._is_proxied(mock_context)

        assert result is False

    def test_returns_true_when_proxy_header_present(self, servicer, mock_context):
        mock_context.invocation_metadata.return_value = [
            ("x-via-proxy", "true"),
        ]

        result = servicer._is_proxied(mock_context)

        assert result is True

    def test_returns_true_when_proxy_header_among_others(self, servicer, mock_context):
        # The stamp is found regardless of its position among real headers.
        mock_context.invocation_metadata.return_value = [
            ("authorization", "Bearer token"),
            ("x-via-proxy", "true"),
            ("user-agent", "grpc-python"),
        ]

        result = servicer._is_proxied(mock_context)

        assert result is True

    def test_returns_false_when_other_headers_present(self, servicer, mock_context):
        mock_context.invocation_metadata.return_value = [
            ("authorization", "Bearer token"),
            ("user-agent", "grpc-python"),
        ]

        result = servicer._is_proxied(mock_context)

        assert result is False

    def test_treats_empty_proxy_header_value_as_absent(self, servicer, mock_context):
        # An empty stamp value classifies as pinned. _is_proxied
        # truthiness-tests metadata.get(_PROXY_HEADER), so "" reads the
        # same as a missing header: an X-Via-Proxy header sent with an
        # empty value carries no admission-class signal and must not flip
        # the stream to re-routable. Anything other than a non-empty stamp
        # keeps the stream pinned to this pod, admitted up to the cap.
        mock_context.invocation_metadata.return_value = [
            ("x-via-proxy", ""),
        ]

        result = servicer._is_proxied(mock_context)

        assert result is False

    def test_honors_self_applied_stamp_from_direct_client(self, servicer, mock_context):
        # Per SR-3.7 audit addition (a) the stamp is trusted as sent: this
        # is a direct (unproxied) client that supplied the header itself,
        # and it is still classified re-routable. That is deliberate, not
        # a gap -- self-classifying only costs the client its own stream
        # (it may be shed early and its retry lands back on this pod), so
        # no anti-spoof hardening is warranted in the data path. The
        # warning is an operator-doc obligation carried by Task 6. This
        # test exists so a later "hardening" change cannot land silently
        # as a bug fix.
        mock_context.peer.return_value = "ipv4:10.0.0.99:5000"
        mock_context.invocation_metadata.return_value = [
            ("user-agent", "grpc-python"),
            ("x-via-proxy", "true"),
        ]

        result = servicer._is_proxied(mock_context)

        assert result is True


class TestPeerIdentityHelperNameContract:
    """
    Name contract in the style of
    ``tests/app/config/settings/test_capacity_settings.py``'s
    ``TestMemorySafeStreamCapNameContract``: the SR-3.7 admission bit
    survives permanently while the peer-identity resolver is deleted
    (SDD SR-4.2). Guards both directions -- a resurrection of
    ``_get_peer_id`` and an over-broad deletion sweep that would take
    ``_is_proxied`` / ``_PROXY_HEADER`` (and with them two-tier
    admission) along with it.
    """

    def test_is_proxied_and_proxy_header_survive(self):
        assert hasattr(EventConsumerServicer, "_is_proxied")
        assert EventConsumerServicer._PROXY_HEADER == "x-via-proxy"

    def test_get_peer_id_is_gone(self):
        assert not hasattr(EventConsumerServicer, "_get_peer_id")


class TestGetNonDurableConsumerNoPeerArgument:
    """
    The servicer no longer resolves peer identity when building the
    consumer (SDD SR-4.2): ``_get_non_durable_consumer`` calls
    ``get_instance`` with exactly the reconnect token plus the two
    filter-group arguments and no fourth positional / ``peer_id``
    keyword. This is the pin that fails loudly if a rebase resurrects
    the parameter and re-threads it through the servicer.
    """

    @pytest.mark.asyncio
    async def test_get_instance_called_without_peer_argument(self, servicer, mocker):
        get_instance = mocker.patch.object(NonDurableQueueConsumer, "get_instance")
        mocker.patch.object(
            EventConsumerServicer,
            "_filter_grps_from_request",
            return_value=(["initial"], ["previous"]),
        )
        first_request = MagicMock()
        first_request.reconnect_token = "token-abc"

        await servicer._get_non_durable_consumer(first_request)

        get_instance.assert_called_once_with("token-abc", ["initial"], ["previous"])
        _, kwargs = get_instance.call_args
        assert "peer_id" not in kwargs


class TestConsumeNonDurableEventsEmptyStream:

    @pytest.mark.asyncio
    async def test_returns_cleanly_when_client_sends_no_messages(
        self, servicer, mock_context, mocker
    ):
        # ConsumeNonDurableEvents admits on the non-durable pool
        # (raise_if_at_capacity() with the default durable_pool=False).
        # Same note as the durable case in ``test_durable_events``:
        # redundant with the autouse before_each, kept to name the admission
        # call this test must clear.
        mocker.patch.object(capacity_guard, "raise_if_at_capacity")

        responses = [
            r
            async for r in servicer.ConsumeNonDurableEvents(
                empty_async_iterator(), mock_context
            )
        ]

        assert responses == []


# The non-durable queue whose stream the client cancels as its consumer
# starts. Its broker name embeds it, as production's does.
_STARTING_CONSUMER_QUEUE_ID = "non-durable-cancelled-as-its-consumer-starts"


@pytest.mark.asyncio
class TestConsumeNonDurableEventsCancelledWhileItsConsumerStarts:
    """
    A client that cancels its stream as soon as it holds the reconnect token,
    while the stream's consumer is still starting, leaves no consumer behind
    (issue b.sb5).

    The token is sent before the consumer starts, so a client that cancels at
    once lands inside the ``basic.consume``. A consumer left behind takes the
    next event and holds it unacknowledged, so the client's token reconnect
    never receives it. That matches the rate and the symptom of the predev
    reconnect failure and is its likeliest cause, though the logs of the
    failed predev runs have not yet confirmed it.

    The rig runs the real RPC, ``NonDurableQueueConsumer.consume``, delayed-ack
    loop and ``merge``. Only the broker edge is doubled: the pool channel and
    a :class:`GatedPumpedQueue`, whose ``basic.consume`` the test holds in
    flight until the client has cancelled.
    """

    @pytest_asyncio.fixture
    async def cancelled_stream(self, servicer, mock_context, mocker):
        queue = GatedPumpedQueue(f"event-queue:{_STARTING_CONSUMER_QUEUE_ID}:nd")
        channel = MagicMock()
        return_channel = mocker.patch.object(
            rabbitmq_connector, "return_channel", new_callable=AsyncMock
        )
        consumer = NonDurableQueueConsumer(queue, _STARTING_CONSUMER_QUEUE_ID, channel)
        mocker.patch.object(
            NonDurableQueueConsumer, "get_instance", return_value=consumer
        )
        delivery = AsyncMock(spec=aio_pika.abc.AbstractIncomingMessage)
        delivery.delivery_tag = 1
        queue.deliver_during_cancel(delivery)

        has_token = asyncio.Event()

        async def _client():
            async for _response in servicer.ConsumeNonDurableEvents(
                non_durable_stream_requests(), mock_context
            ):
                has_token.set()

        client = asyncio.ensure_future(_client())
        await within_deadline(has_token.wait(), "the client got no reconnect token")
        await within_deadline(
            queue.consuming.wait(), "the stream did not start its consumer"
        )
        client.cancel()
        # The gate is still closed here, so this returning is what pins "the
        # stream is released at once": a start that waited for the RPC would
        # never end, and the hang guard would fail the fixture.
        await end_task(client, "the cancelled stream did not end")
        queue.open_gate()
        await settle_reclaims()

        return SimpleNamespace(
            queue=queue,
            delivery=delivery,
            return_channel=return_channel,
            channel=channel,
        )

    async def test_the_basic_consume_is_not_cancelled(self, cancelled_stream):
        # aiormq would answer a cancelled RPC by closing the pool channel,
        # ending every other stream packed on it.
        assert cancelled_stream.queue.consume_cancelled is False

    async def test_the_consumer_is_cancelled_once_it_has_started(
        self, cancelled_stream
    ):
        cancelled_stream.queue.cancel.assert_awaited_once_with(PUMP_CONSUMER_TAG)

    async def test_a_delivery_arriving_meanwhile_is_requeued(self, cancelled_stream):
        cancelled_stream.delivery.nack.assert_awaited_once_with(requeue=True)

    async def test_that_delivery_is_never_acked(self, cancelled_stream):
        cancelled_stream.delivery.ack.assert_not_awaited()

    async def test_the_pool_channel_is_released_exactly_once(self, cancelled_stream):
        assert (
            releases_of(cancelled_stream.return_channel, cancelled_stream.channel) == 1
        )


class TestConsumeNonDurableEventsPassesClassificationToGuard:
    """
    The classification actually reaches admission.

    _is_proxied could be perfectly correct and never consulted, which
    would silently disable the whole two-tier admission scheme without
    failing any test in TestIsProxied. These tests drive the real RPC and
    assert on the arguments of the patched guard call at
    ``non_durable_events_rpc.py`` -- the same
    ``assert_called_once_with`` pattern the integration suite uses in
    ``tests/integration_tests/grpc/test_capacity_guard.py``. The empty
    request iterator is enough: admission is the first statement in the
    method, ahead of the first ``anext``.
    """

    @staticmethod
    async def _drive(servicer, context):
        return [
            r
            async for r in servicer.ConsumeNonDurableEvents(
                empty_async_iterator(), context
            )
        ]

    @pytest.mark.asyncio
    async def test_stamped_request_admits_as_re_routable(
        self, servicer, mock_context, mocker
    ):
        guard = mocker.patch.object(capacity_guard, "raise_if_at_capacity")
        mock_context.invocation_metadata.return_value = [
            ("x-via-proxy", "true"),
        ]

        await self._drive(servicer, mock_context)

        guard.assert_called_once_with(re_routable=True)

    @pytest.mark.asyncio
    async def test_unstamped_request_admits_as_pinned(
        self, servicer, mock_context, mocker
    ):
        guard = mocker.patch.object(capacity_guard, "raise_if_at_capacity")

        await self._drive(servicer, mock_context)

        guard.assert_called_once_with(re_routable=False)

    @pytest.mark.asyncio
    async def test_stamped_and_unstamped_requests_differ_in_classification(
        self, servicer, mock_context, mocker
    ):
        # Both directions in one test, so the pin survives even if the two
        # tests above are read as asserting an unchanging constant: the
        # argument has to track the request, not just happen to match.
        guard = mocker.patch.object(capacity_guard, "raise_if_at_capacity")

        mock_context.invocation_metadata.return_value = [
            ("x-via-proxy", "true"),
        ]
        await self._drive(servicer, mock_context)

        mock_context.invocation_metadata.return_value = []
        await self._drive(servicer, mock_context)

        assert [call.kwargs["re_routable"] for call in guard.call_args_list] == [
            True,
            False,
        ]
