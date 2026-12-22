# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Every RPC authenticates before its work and admits before it authenticates, and
a refused stream commits nothing before the refusal.
"""

import inspect

import grpc
import pytest

from app.grpc.event_consumer_servicer import (
    EventConsumerServicer,
)
from notification_common.errors.error_details import ErrorDetails
from notification_common.errors.errors import (
    AuthenticationError,
    ChannelNotAvailableError,
)
from tests.app.grpc.event_consumer_servicer.rpcs import (
    AUTHENTICATED_RPCS,
    REQUEST_STREAMING_RPCS,
    RPCS,
    STREAMING_RPCS,
    STREAM_OPENERS,
    drive_delete_durable_queue,
    empty_async_iterator,
    install_consume_non_durable_events,
    install_delete_durable_queue,
    open_consume_non_durable_events,
)


class TestAuthenticatedRpcs:
    """
    Every RPC validates the caller's token before doing any work.

    Token validation used to ride along on durable queue naming, which
    resolved the caller's principal. Naming no longer touches an identity,
    so each entry point calls ``authenticate`` on purpose. Without it a
    deployment running with authentication on but the permissions service
    off would serve unauthenticated requests, and nothing else on the
    request path would notice.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", AUTHENTICATED_RPCS)
    async def test_awaits_authenticate(
        self, rpc, servicer, mock_context, mocker, patched_authenticate
    ):
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)
        authenticate = patched_authenticate()

        await drive_rpc(servicer, mock_context)

        # assert_awaited, not assert_called: an un-awaited coroutine would
        # validate nothing while still recording the call.
        authenticate.assert_awaited_once_with()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", AUTHENTICATED_RPCS)
    async def test_a_rejected_token_ends_the_rpc(
        self, rpc, servicer, mock_context, mocker, patched_authenticate
    ):
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)
        patched_authenticate(side_effect=AuthenticationError("Token expired"))

        with pytest.raises(AuthenticationError, match="Token expired"):
            await drive_rpc(servicer, mock_context)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", AUTHENTICATED_RPCS)
    async def test_a_rejected_token_runs_no_downstream_work(
        self, rpc, servicer, mock_context, mocker, patched_authenticate
    ):
        """
        The ordering pin: the token is checked BEFORE the RPC does the
        thing the caller asked for.

        Without this, ``await authenticate()`` could sit at the bottom of
        every one of these methods -- the queue would already be deleted,
        the stream already opened -- and the test above would still pass,
        because the error still reaches the client either way.
        """
        install_downstream, drive_rpc = rpc
        downstream = install_downstream(mocker)
        patched_authenticate(side_effect=AuthenticationError("Token expired"))

        with pytest.raises(AuthenticationError):
            await drive_rpc(servicer, mock_context)

        downstream.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_rejected_token_maps_to_unauthenticated(
        self, servicer, mock_context, mocker, patched_authenticate
    ):
        # The status the client actually receives. ``ExceptionInterceptor``
        # aborts with ``ErrorDetails(error).grpc_code``, so the error raised
        # out of the RPC is fed through that same mapping here rather than
        # re-stating 401 -> UNAUTHENTICATED as a constant this file invents.
        install_delete_durable_queue(mocker)
        patched_authenticate(side_effect=AuthenticationError("Token expired"))

        with pytest.raises(AuthenticationError) as exc_info:
            await drive_delete_durable_queue(servicer, mock_context)

        assert ErrorDetails(exc_info.value).grpc_code == grpc.StatusCode.UNAUTHENTICATED


class TestConsumeNonDurableEventsAdmissionPrecedesAuthentication:
    """
    A capacity refusal must not be turned into an authentication failure.

    ``raise_if_at_capacity`` stays the first statement in the RPC because a
    shed re-routable stream is re-routed by the proxy's retry policy
    (retryOn resource-exhausted, SDD SR-3.7), and Envoy decides
    retryability from the response headers alone -- so the refusal has to
    arrive as a trailers-only RESOURCE_EXHAUSTED. Calling ``authenticate``
    first would put its own 401 ahead of that refusal, silently breaking
    re-routing.

    First statement in the METHOD is the requirement. The shared
    ``AuthInterceptor`` resolves the token above the handler, so a caller
    whose token does not resolve is refused UNAUTHENTICATED before the
    guard is reached -- deliberately, since such a request fails
    identically on every pod. What is pinned here is the ordering for every
    caller whose token does resolve.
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
    async def test_a_refused_stream_never_reaches_authentication(
        self, servicer, mock_context, capacity_guard_rejections, patched_authenticate
    ):
        authenticate = patched_authenticate()
        capacity_guard_rejections(non_durable_rejects=True)

        with pytest.raises(ChannelNotAvailableError):
            await self._drive(servicer, mock_context)

        authenticate.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_admitted_stream_still_authenticates(
        self, servicer, mock_context, capacity_guard_rejections, patched_authenticate
    ):
        # The other half of the ordering: admission passing must not let the
        # stream skip the token check.
        authenticate = patched_authenticate()
        capacity_guard_rejections()

        await self._drive(servicer, mock_context)

        authenticate.assert_awaited_once_with()


class TestAdmissionPrecedesAuthenticationOnEveryGuardedRpc:
    """
    The same ordering, asserted across the whole surface rather than on the
    one stream it was first written for.

    Every RPC in ``RPCS`` opens with ``raise_if_at_capacity`` -- the
    durable ones on the durable pool, the non-durable stream on its own --
    and each has to keep it AHEAD of ``authenticate``. The reason is the
    same everywhere: a saturated pod must answer a caller whose token
    resolves with the status that caller retries or re-routes on, not with
    a 401 about a credential the RPC never got as far as needing. (A caller
    whose token does not resolve is refused UNAUTHENTICATED by the shared
    interceptor above the handler, which is intended and is stated on
    ``ConsumeNonDurableEvents``.) Pinning it only on the non-durable stream
    left the other six free to drift, and the drift is invisible -- both
    orderings return an error, just a different one.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", AUTHENTICATED_RPCS)
    async def test_a_refused_call_never_reaches_authentication(
        self,
        rpc,
        servicer,
        mock_context,
        mocker,
        capacity_guard_rejections,
        patched_authenticate,
    ):
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)
        authenticate = patched_authenticate()
        # Both pools refused, because which one a given RPC checks is the
        # RPC's business -- what is asserted is that whichever it checks,
        # it checks it first.
        capacity_guard_rejections(non_durable_rejects=True, durable_rejects=True)

        with pytest.raises(ChannelNotAvailableError):
            await drive_rpc(servicer, mock_context)

        authenticate.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", AUTHENTICATED_RPCS)
    async def test_a_refused_call_does_no_downstream_work(
        self, rpc, servicer, mock_context, mocker, capacity_guard_rejections
    ):
        install_downstream, drive_rpc = rpc
        downstream = install_downstream(mocker)
        capacity_guard_rejections(non_durable_rejects=True, durable_rejects=True)

        with pytest.raises(ChannelNotAvailableError):
            await drive_rpc(servicer, mock_context)

        downstream.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", AUTHENTICATED_RPCS)
    async def test_a_refused_call_maps_to_resource_exhausted(
        self, rpc, servicer, mock_context, mocker, capacity_guard_rejections
    ):
        # The status the caller actually receives, through the same
        # ``ErrorDetails`` mapping the exception interceptor aborts with.
        # It is what the proxy's retry policy keys on, so it has to be the
        # same on every guarded RPC.
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)
        capacity_guard_rejections(non_durable_rejects=True, durable_rejects=True)

        with pytest.raises(ChannelNotAvailableError) as exc_info:
            await drive_rpc(servicer, mock_context)

        assert (
            ErrorDetails(exc_info.value).grpc_code == grpc.StatusCode.RESOURCE_EXHAUSTED
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rpc", AUTHENTICATED_RPCS)
    async def test_an_admitted_call_still_authenticates(
        self,
        rpc,
        servicer,
        mock_context,
        mocker,
        capacity_guard_rejections,
        patched_authenticate,
    ):
        # The other half: admission passing must not let the call skip the
        # token check, which is what "guard first" would look like if the
        # guard had simply swallowed the rest of the method.
        install_downstream, drive_rpc = rpc
        install_downstream(mocker)
        authenticate = patched_authenticate()
        capacity_guard_rejections()

        await drive_rpc(servicer, mock_context)

        authenticate.assert_awaited_once_with()


async def _collect_until_refused(response_stream):
    """
    Iterate ``response_stream`` to its capacity refusal, keeping whatever it
    yielded on the way there.
    """
    yielded = []

    with pytest.raises(ChannelNotAvailableError):
        async for response in response_stream:
            yielded.append(response)

    return yielded


class TestRefusedStreamsCommitNothingBeforeTheRefusal:
    """
    A capacity refusal on a streaming RPC has to leave as a trailers-only
    response.

    These streams' HTTPProxy routes retry resource-exhausted (SDD SR-3.7)
    and Envoy reads retryability off the response headers alone, so a single
    response -- or one initial-metadata send -- committed above
    ``raise_if_at_capacity`` silently costs the stream its re-route. That is
    what keeps the guard the first statement in each of these methods.

    On the three durable RPCs the "yields nothing" arm pins against a
    response-committing statement introduced above the guard, not against
    the guard being relocated below the method's existing yield site: the
    reused install halves patch their downstream to a generator that yields
    nothing, so a relocated guard still collects an empty list.
    ``TestAdmissionPrecedesAuthenticationOnEveryGuardedRpc`` catches that
    form of the drift instead. ``ConsumeNonDurableEvents`` is unaffected,
    because its first yield is the reconnect token.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("install_downstream, open_stream", STREAMING_RPCS)
    async def test_a_refused_stream_yields_no_responses(
        self,
        install_downstream,
        open_stream,
        servicer,
        mock_context,
        mocker,
        capacity_guard_rejections,
    ):
        install_downstream(mocker)
        capacity_guard_rejections(non_durable_rejects=True, durable_rejects=True)
        response_stream, _ = open_stream(servicer, mock_context)

        yielded = await _collect_until_refused(response_stream)

        assert yielded == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("install_downstream, open_stream", STREAMING_RPCS)
    async def test_a_refused_stream_sends_no_initial_metadata(
        self,
        install_downstream,
        open_stream,
        servicer,
        mock_context,
        mocker,
        capacity_guard_rejections,
    ):
        # Initial metadata commits the very headers Envoy reads
        # retryability off, so sending it above the guard breaks the
        # re-route exactly as a yielded response would -- while leaving the
        # list the test above asserts on empty, so only this assertion can
        # catch it. Distinct from that test only because ``mock_context``
        # makes ``send_initial_metadata`` an ``AsyncMock``: an awaited drift
        # against a plain MagicMock would die as a TypeError naming neither
        # metadata nor trailers, failing both tests identically.
        install_downstream(mocker)
        capacity_guard_rejections(non_durable_rejects=True, durable_rejects=True)
        response_stream, _ = open_stream(servicer, mock_context)

        await _collect_until_refused(response_stream)

        mock_context.send_initial_metadata.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("install_downstream, open_stream", REQUEST_STREAMING_RPCS)
    async def test_a_refused_stream_never_reads_from_the_client(
        self,
        install_downstream,
        open_stream,
        servicer,
        mock_context,
        mocker,
        capacity_guard_rejections,
    ):
        # The replay half of the contract: the proxy re-sends the request
        # bytes to another pod, so a refusing pod that had already consumed
        # a ManageDeadLetteredEvents REPLAY or DISCARD would let that action
        # be acted on twice.
        install_downstream(mocker)
        capacity_guard_rejections(non_durable_rejects=True, durable_rejects=True)
        response_stream, requests = open_stream(servicer, mock_context)

        await _collect_until_refused(response_stream)

        assert requests.reads == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("install_downstream, open_stream", REQUEST_STREAMING_RPCS)
    async def test_an_admitted_stream_does_read_from_the_client(
        self,
        install_downstream,
        open_stream,
        servicer,
        mock_context,
        mocker,
        capacity_guard_rejections,
    ):
        # Non-vacuity for the pin above: a recording stream that never
        # incremented would satisfy "reads nothing" while asserting nothing
        # at all.
        install_downstream(mocker)
        capacity_guard_rejections()
        response_stream, requests = open_stream(servicer, mock_context)

        async for _ in response_stream:
            pass

        assert requests.reads > 0

    def test_every_streaming_rpc_has_an_opener(self):
        # ``STREAM_OPENERS`` is hand-listed, so a streaming RPC added to
        # ``RPCS`` later would inherit the AUTHENTICATED_RPCS pins
        # automatically while being silently omitted from the ones in this
        # class -- quietly falsifying the "on every streaming RPC" claim the
        # docstring above makes. An async generator function is exactly what
        # a gRPC response stream is served by, so it separates the four
        # streaming RPCs from the three unary CRUD ones.
        streaming = {
            name
            for name in RPCS
            if inspect.isasyncgenfunction(getattr(EventConsumerServicer, name))
        }

        assert streaming == set(STREAM_OPENERS)

    def test_every_request_streaming_rpc_is_pinned(self):
        # The guard above closes only half the hole: a client-streaming RPC
        # added later would be forced into ``STREAM_OPENERS`` by it, yet
        # could still be omitted from the hand-listed
        # ``REQUEST_STREAMING_RPCS`` and so from the two pins that are the
        # only place the "never reads from the client" half of the contract
        # is observable. ``request_iterator`` is what gRPC names the client
        # stream, and ``inspect.signature`` reads it through
        # ``trace_grpc_event_stream`` because that decorator wraps with
        # ``functools.wraps``.
        request_streaming = {
            name
            for name in RPCS
            if "request_iterator"
            in inspect.signature(getattr(EventConsumerServicer, name)).parameters
        }

        assert request_streaming == {param.id for param in REQUEST_STREAMING_RPCS}

    @pytest.mark.asyncio
    async def test_an_admitted_stream_yields_its_first_response(
        self, servicer, mock_context, mocker, capacity_guard_rejections
    ):
        # Non-vacuity for the "yields nothing" pin: the same opener, driven
        # on the one of the four whose first response needs no broker
        # message -- the non-durable stream opens by handing the caller its
        # reconnect token -- does produce a response to collect.
        install_consume_non_durable_events(mocker)
        capacity_guard_rejections()
        response_stream, _ = open_consume_non_durable_events(servicer, mock_context)

        yielded = [response async for response in response_stream]

        assert len(yielded) == 1
