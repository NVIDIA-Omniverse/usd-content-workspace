# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``ConsumeNonDurableEvents`` RPC and its stream helpers.

``NonDurableEventsRpc`` is a mixin over ``EventConsumerServicerBase``;
``EventConsumerServicer`` is composed from it.
"""

import logging
from contextlib import aclosing
from typing import AsyncIterator, AsyncGenerator, List

import grpc

from notification_common.access_log import record_request_message
from notification_common.observability import tracing as common_tracing

from app.grpc.grpc_helpers import (
    describe_non_durable_request,
    convert_to_models,
)
from app.grpc.servicer_base import EventConsumerServicerBase
from app.lib.auth import authenticate
from app.lib.models.filter_group import FilterGroup
from app.lib.observability.access_log_params import filter_groups_params
from app.lib.rabbitmq import (
    NonDurableQueueConsumer,
    capacity_guard,
)
from app.lib.queue_ids import validate_reconnect_token
from app.lib.observability import tracing
from app.lib.streams import merge
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeNonDurableEventsRequest,
    ConsumeNonDurableEventsResponse,
    FilterUpdateAck,
)

# Lines moved out of event_consumer_servicer keep its logger, as the docs name it.
logger = logging.getLogger("app.grpc.event_consumer_servicer")


class NonDurableEventsRpc(EventConsumerServicerBase):

    @tracing.trace_grpc_event_stream(
        stream_name="grpc.consume_non_durable_events",
        attributes={"stream_type": "non_durable"},
    )
    async def ConsumeNonDurableEvents(
        self,
        request_iterator: AsyncIterator[ConsumeNonDurableEventsRequest],
        context: grpc.aio.ServicerContext,
    ):
        # This check must stay the first statement in the method, ahead of
        # initial metadata and the first yield. A shed re-routable stream is
        # re-routed by the proxy's retry policy (retryOn resource-exhausted,
        # SDD SR-3.7), and Envoy decides whether a gRPC response is retryable
        # from the response headers alone -- so the refusal has to arrive as a
        # trailers-only response. Moving the check below anything that commits
        # a response silently breaks re-routing. The wire-level frame
        # assertions in
        # tests/integration_tests/grpc/test_capacity_refusal_is_trailers_only.py
        # catch a response committed ahead of the refusal on this RPC, and the
        # streaming-refusal pins in
        # TestRefusedStreamsCommitNothingBeforeTheRefusal, in
        # tests/app/grpc/event_consumer_servicer/test_rpc_admission.py, catch
        # the same drift on every streaming RPC, including the durable methods,
        # where a guard moved below the existing yield site is instead caught
        # by the admission-ordering pins in
        # TestAdmissionPrecedesAuthenticationOnEveryGuardedRpc in that same
        # file. Those pins catch a different drift: the guard falling below
        # authenticate() on every guarded RPC.
        #
        # What this requirement is NOT: a claim that the guard is the first
        # thing the pod does. The shared AuthInterceptor resolves the caller's
        # bearer token above this handler, so a request whose token does not
        # resolve is refused UNAUTHENTICATED before the guard is ever
        # consulted, and the proxy's retryOn resource-exhausted policy does
        # not re-route it. That is intended: such a request fails identically
        # on every pod, so retrying it would spend fleet retry budget during a
        # saturation incident to reach the same refusal, and an unauthenticated
        # caller no longer learns that the pod is saturated. The requirement
        # above is a statement about the servicer method, and it holds
        # verbatim for every caller whose token resolves. Residual cost, known
        # and accepted: under a principal_source of opaque or userInfoService
        # the interceptor's resolution is a network round trip an over-capacity
        # pod pays before refusing, repeated on each retry; under jwt it is a
        # local signature verification against a process-cached JWKS, refetched
        # only when auth_context_ttl lapses or the token's kid is unknown; at
        # the shipped default (jwtUnverified) it is a local payload decode.
        capacity_guard.raise_if_at_capacity(re_routable=self._is_proxied(context))

        await authenticate()

        try:
            first_request = await anext(request_iterator)
        except StopAsyncIteration:
            return

        # The token becomes the non-durable queue's broker name, so its
        # length and alphabet are constrained here, at the boundary, rather
        # than several layers down where the failure is an AMQP
        # frame-building error.
        #
        # Guarded on non-empty because proto3 has no absent string: a first
        # request that carries no token at all -- the ordinary fresh-stream
        # case, which the `is_reconnect` span attribute below reads off the
        # same emptiness -- arrives here as "", which is not a token to
        # validate against a pattern that requires one. The REST
        # halves do not need the guard: an omitted query parameter or header
        # is None there, and an explicitly empty one is a supplied value that
        # names no queue.
        if first_request.reconnect_token:
            validate_reconnect_token(first_request.reconnect_token)

        consumer = await self._get_non_durable_consumer(first_request)

        try:
            # `consumer.queue_id` IS this stream's reconnect token, so the
            # span carries the redacted reference instead. It is stable, so
            # the stream is still followable across pods and across the
            # log lines that name the same reference.
            common_tracing.add_current_span_attributes(
                queue_ref=consumer.queue_ref,
                is_reconnect=first_request.reconnect_token != "",
            )

            # Send an initial response with the reconnect_token.
            #
            # The capability flag rides every response on this stream, not
            # just this one: proto3 has no absent bool, so a flag set here
            # alone would have this server telling the client
            # `supports_filter_update_acks=false` on every event response
            # that follows. It is a statement about the server, so it is
            # true wherever it is read.
            #
            # What this connect did with the filter set the opening request
            # named is `get_instance`'s verdict, recorded on the consumer
            # rather than re-derived here from the request's shape. It is a
            # statement about the request received, not about the queue's
            # resulting state. It is three-valued, and both tests below read
            # one of the three:
            #
            # `is not None` gates the acknowledgement, because the two
            # non-None values are exactly the connects whose request named a
            # filter set -- a fresh connect, and a reconnect whose
            # connect-time update ran. That is the only way a client that
            # reconnected with a token AND an update learns the server
            # processed the update, since it is applied before this stream
            # yields anything. None is the reconnect that named no set on
            # this connect -- no filter groups and no previous filter groups
            # -- so the server was told nothing to echo and acknowledges
            # nothing. The echo below is never empty: a fresh connect must
            # name `filter_groups`, because `get_instance` rejects a
            # request carrying neither `filter_groups` nor `queue_id`, and
            # a reconnect that names one of `filter_groups` and
            # `previous_filter_groups` names both, because `get_instance`
            # rejects either half on its own.
            #
            # `is False` -- never `not ...`, which without the gate above
            # would read the token-only reconnect's None as unchanged -- sets
            # `unchanged` only for the connect whose update named two equal
            # sets as sent, so no bind or unbind call was issued.
            initial_ack = None
            if consumer.connect_time_update_changed is not None:
                initial_ack = FilterUpdateAck(
                    applied_filter_groups=first_request.filter_groups,
                    unchanged=consumer.connect_time_update_changed is False,
                )

            yield ConsumeNonDurableEventsResponse(
                reconnect_token=consumer.queue_id,
                supports_filter_update_acks=True,
                filter_update_ack=initial_ack,
            )

            # Same merge-of-broker-ops shape as the two ack streams, so it
            # gets the same classification: `update_queue` binds and
            # unbinds against the consumer's channel, so a filter update
            # racing the broker's cancellation of that channel fails here,
            # ahead of the event side's liveness poll. The filter-update
            # acknowledgement is yielded from inside this wrapper, for the
            # reason given at the yield.
            async with self._dead_channel_mapped(consumer.queue.name):
                # Combine the two async streams
                async with aclosing(
                    merge(
                        self._stream_events_from_non_durable_queue(consumer),
                        self._listen_for_filter_updates(request_iterator),
                    )
                ) as streamer:
                    async for stream_response in streamer:
                        if isinstance(stream_response, ConsumeNonDurableEventsResponse):
                            # It is from the stream consuming messages so send it out.
                            yield stream_response
                        else:
                            (
                                new_f_grps,
                                prev_f_grps,
                            ) = await self._filter_grps_from_request(stream_response)

                            # It is from the stream listening for new requests to
                            # update the filters.
                            newly_received_filters = new_f_grps

                            changed = await consumer.update_queue(
                                newly_received_filters, prev_f_grps
                            )

                            # The acknowledgement is yielded here, after the
                            # await, and never from
                            # `_listen_for_filter_updates`: `merge` forwards
                            # from each source as soon as an item is
                            # available and gives no ordering between them, so
                            # an acknowledgement yielded by the listener could
                            # reach the client before the bind and unbind
                            # calls the update required have returned. It
                            # also stays inside `_dead_channel_mapped`, so a
                            # channel the broker killed while the update was
                            # applied still ends the stream as a cancelled
                            # consumer rather than acknowledging an update
                            # that did not land. A rejected update raises out
                            # of `update_queue` above and is never
                            # acknowledged.
                            ack = FilterUpdateAck(
                                applied_filter_groups=stream_response.filter_groups,
                                unchanged=not changed,
                            )
                            yield ConsumeNonDurableEventsResponse(
                                reconnect_token=consumer.queue_id,
                                supports_filter_update_acks=True,
                                filter_update_ack=ack,
                            )

                            # Counts only: the filter groups name resources and
                            # `queue_id` is the reconnect token, so neither goes
                            # into a log line. See
                            # `describe_non_durable_request`.
                            logger.info(
                                "filter update acknowledged: queue_ref=%s "
                                "filter_groups=%d unchanged=%s",
                                consumer.queue_ref,
                                len(stream_response.filter_groups),
                                not changed,
                            )
        finally:
            await consumer.cleanup_channel()

    # SR-3.7 admission-class stamp. The chart-side X-Via-Proxy injection is
    # retained permanently (b.jfs is closed as superseded).
    _PROXY_HEADER = "x-via-proxy"

    @staticmethod
    def _is_proxied(context: grpc.aio.ServicerContext) -> bool:
        """
        Return True if a retry of this stream can land on another pod.

        The X-Via-Proxy stamp means the request arrived through the
        per-request load-balanced proxy path, so the client's retry is
        routed afresh and this stream is re-routable: it is shed at the
        shed threshold, below the memory cap (SDD SR-3.7). An unstamped
        request reached this pod directly, is pinned to it for the life
        of the stream, and is therefore admitted all the way up to the
        cap.

        The stamp is trusted as sent. A direct client that supplies the
        header self-classifies as re-routable and may be shed early;
        that only costs it its own stream, so no anti-spoof hardening is
        warranted here. Operator docs carry the warning.
        """
        metadata = dict(context.invocation_metadata())
        return bool(metadata.get(NonDurableEventsRpc._PROXY_HEADER))

    @classmethod
    async def _get_non_durable_consumer(
        cls,
        first_request: ConsumeNonDurableEventsRequest,
    ) -> NonDurableQueueConsumer:
        # Summarised rather than interpolated: the request carries the
        # client's reconnect_token, and rendering the message would print
        # it. See `describe_non_durable_request`.
        logger.info(
            "Received first consume non-durable request from stream: %s",
            describe_non_durable_request(first_request),
        )

        initial_filter_grps, prev_filter_grps = await cls._filter_grps_from_request(
            first_request
        )

        return await NonDurableQueueConsumer.get_instance(
            first_request.reconnect_token,
            initial_filter_grps,
            prev_filter_grps,
        )

    @staticmethod
    async def _stream_events_from_non_durable_queue(
        consumer: NonDurableQueueConsumer,
    ) -> AsyncGenerator[ConsumeNonDurableEventsResponse, None]:

        async for event_msg in consumer.consume():
            response = EventConsumerServicerBase._build_event_response(
                event_msg,
                ConsumeNonDurableEventsResponse(
                    reconnect_token=consumer.queue_id,
                    supports_filter_update_acks=True,
                ),
            )

            yield response  # type: ignore

    @classmethod
    async def _listen_for_filter_updates(
        cls, request_iterator: AsyncIterator[ConsumeNonDurableEventsRequest]
    ) -> AsyncGenerator[ConsumeNonDurableEventsRequest, None]:

        async for request in request_iterator:
            # Summarised for the same reason as the first request: every
            # message on this stream repeats the client's reconnect_token.
            logger.info(
                "Received consume non-durable request for filter update: %s",
                describe_non_durable_request(request),
            )

            # A request that names no set at all is not an update and is
            # dropped here, unacknowledged: there is nothing to echo, and an
            # empty echo would report that the client asked for no filter
            # groups at all.
            # Every request that names a set is forwarded, including one
            # whose two sets are equal -- the "filters are unchanged, do
            # nothing" predicate lives in `update_queue` and only there, and
            # the caller needs its verdict to acknowledge the no-op. The
            # conversion to filter-group models happens once, in the merged
            # loop, where the update is applied.
            if not request.filter_groups and not request.previous_filter_groups:
                continue

            # One request-message access record per update, written before the
            # next message is read, with the new set only: the previous set and
            # the reconnect token are never recorded. The library places it at
            # the message's position in the stream, and writes nothing while
            # access records are off or the call is filtered out.
            record_request_message(filter_groups_params(request.filter_groups))

            yield request

    @staticmethod
    async def _filter_grps_from_request(request):
        new_filter_groups: List[FilterGroup] = convert_to_models(
            request.filter_groups  # type: ignore
        )

        previous_filter_groups: List[FilterGroup] = convert_to_models(
            request.previous_filter_groups  # type: ignore
        )

        return new_filter_groups, previous_filter_groups
