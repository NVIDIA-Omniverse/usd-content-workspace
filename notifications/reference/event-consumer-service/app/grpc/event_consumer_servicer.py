# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Event Consumer gRPC servicer, composed from its RPC mixins.

``EventConsumerServicer`` carries the durable consume, ack and queue-CRUD RPCs.
It is composed with ``NonDurableEventsRpc`` (``ConsumeNonDurableEvents``) and
``DeadLetteredEventsRpc`` (``ManageDeadLetteredEvents``) over
``EventConsumerServicerBase``, so it keeps this import path and serves all seven
RPCs.
"""

import logging
from contextlib import aclosing
from typing import AsyncIterator, AsyncGenerator

import grpc

from notification_common.observability import tracing as common_tracing

from app.config import settings
from app.grpc.dead_lettered_events_rpc import DeadLetteredEventsRpc
from app.grpc.grpc_helpers import (
    validate_consume_durable_request,
    convert_to_models,
)
from app.grpc.non_durable_events_rpc import NonDurableEventsRpc
from app.lib.auth import authenticate
from app.lib.models.event_message import EventMessage
from app.lib.rabbitmq import (
    DurableQueueConsumer,
    capacity_guard,
)
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.queue_ids import validate_queue_id
from app.lib.observability.consumer_metrics import consumer_metrics
from app.lib.observability import tracing
from app.lib.streams import merge
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeDurableEventsRequest,
    ConsumeDurableEventsResponse,
    ConsumeDurableEventsWithAcksRequest,
    ConsumeDurableEventsWithAcksResponse,
    CreateDurableQueueRequest,
    CreateDurableQueueResponse,
    DeleteDurableQueueRequest,
    DeleteDurableQueueResponse,
    UpdateDurableQueueRequest,
    UpdateDurableQueueResponse,
)

logger = logging.getLogger(__name__)


# The generated EventConsumerServiceServicer must stay last in the MRO, reached
# only through the mixins' shared base, or its UNIMPLEMENTED stubs shadow the RPCs.
class EventConsumerServicer(NonDurableEventsRpc, DeadLetteredEventsRpc):

    @tracing.trace_grpc_event_stream(
        stream_name="grpc.consume_durable_events", attributes={"stream_type": "durable"}
    )
    async def ConsumeDurableEvents(
        self,
        request: ConsumeDurableEventsRequest,
        context: grpc.aio.ServicerContext,
    ):
        # This check must stay the first statement in the method: this RPC's
        # HTTPProxy route retries resource-exhausted (SDD SR-3.7), so the
        # refusal has to leave as a trailers-only response, and nothing above
        # it may commit a response. "First statement in the method" is the
        # requirement -- the shared AuthInterceptor's token resolution runs
        # above the handler and refuses an unresolvable token UNAUTHENTICATED
        # before the guard is reached, which is intended. See
        # ConsumeNonDurableEvents for the full rationale.
        capacity_guard.raise_if_at_capacity(durable_pool=True)

        await authenticate()

        # Validation comes before the log line and the span attribute, not
        # after them. The queue id is client-controlled and unbounded until
        # it is checked, so logging it first would let a single rejected
        # request write an arbitrarily large log line -- and let a caller
        # choose the text that appears in it.
        await validate_consume_durable_request(request, context)

        logger.info("Received consume durable request for queue %s", request.queue_id)

        common_tracing.add_current_span_attributes(queue_id=request.queue_id)

        async for event_msg in DurableQueueConsumer.consume(request.queue_id):
            response = self._build_event_response(
                event_msg, ConsumeDurableEventsResponse()
            )
            yield response

    @tracing.trace_grpc_event_stream(
        stream_name="grpc.consume_durable_events_with_acks",
        attributes={"stream_type": "durable_with_acks"},
    )
    async def ConsumeDurableEventsWithAcks(
        self,
        request_iterator: AsyncIterator[ConsumeDurableEventsWithAcksRequest],
        context: grpc.aio.ServicerContext,
    ):
        # This check must stay the first statement in the method: this RPC's
        # HTTPProxy route retries resource-exhausted (SDD SR-3.7), so the
        # refusal has to leave as a trailers-only response, and nothing above
        # it may commit a response or read the client's request stream.
        # "First statement in the method" is the requirement -- the shared
        # AuthInterceptor's token resolution runs above the handler and
        # refuses an unresolvable token UNAUTHENTICATED before the guard is
        # reached, which is intended. See ConsumeNonDurableEvents for the full
        # rationale.
        capacity_guard.raise_if_at_capacity(durable_pool=True)

        await authenticate()

        try:
            first_request = await anext(request_iterator)
        except StopAsyncIteration:
            return

        # Validated before it is logged or stamped on the span, for the
        # reason given in ConsumeDurableEvents.
        await validate_consume_durable_request(first_request, context)

        logger.info(
            "Received consume durable with acks request for queue %s",
            first_request.queue_id,
        )

        common_tracing.add_current_span_attributes(
            queue_id=first_request.queue_id,
        )

        generator, ack_tracker = await DurableQueueConsumer.consume_with_acks(
            first_request.queue_id
        )

        try:
            # The broker name is resolved here rather than inside the
            # mapping below: it is the same cheap derivation from the queue
            # id the consume above just made, and keeping the await out of
            # the exception path means a failure to resolve it can never
            # displace the error being classified. It sits inside the try
            # so that failure still closes the generator.
            queue_name = await DurableQueueConsumer._queue_name(first_request.queue_id)

            # Both settle verbs (ack and nack) are covered symmetrically
            # because the wrapper sits above the whole merge.
            async with self._dead_channel_mapped(queue_name):
                async with aclosing(
                    merge(
                        self._stream_events_from_durable_queue_with_acks(generator),
                        self._listen_for_durable_acks(request_iterator, ack_tracker),
                    )
                ) as streamer:
                    async for stream_response in streamer:
                        if isinstance(
                            stream_response, ConsumeDurableEventsWithAcksResponse
                        ):
                            yield stream_response
        finally:
            await generator.aclose()

    async def CreateDurableQueue(
        self, request: CreateDurableQueueRequest, context: grpc.aio.ServicerContext
    ):
        capacity_guard.raise_if_at_capacity(durable_pool=True)

        await authenticate()

        # A proto3 scalar string defaults to "" when unset, so an empty
        # queue_id means the client did not supply one. Validate any
        # supplied id before touching the broker, mirroring the
        # empty-filters validation-before-broker precedent -- and before
        # the request reaches the log line below, for the reason given in
        # ConsumeDurableEvents.
        queue_id = request.queue_id or None
        if queue_id is not None:
            validate_queue_id(queue_id)

        logger.info(
            "Received create durable queue request for queue %s with "
            "%d filter group(s)",
            queue_id,
            len(request.filter_groups),
        )
        # get the filter groups for the request
        filter_groups = convert_to_models(request.filter_groups)  # type: ignore

        queue_id, created = await DurableQueueConsumer.create_queue(
            filter_groups, queue_id=queue_id
        )

        return CreateDurableQueueResponse(queue_id=queue_id, created=created)

    async def DeleteDurableQueue(
        self, request: DeleteDurableQueueRequest, _context: grpc.aio.ServicerContext
    ):
        capacity_guard.raise_if_at_capacity(durable_pool=True)

        await authenticate()

        # Validated before it is logged, for the reason given in
        # ConsumeDurableEvents.
        validate_queue_id(request.queue_id)

        logger.info(
            "Received delete durable queue request for queue %s", request.queue_id
        )

        await DurableQueueConsumer.delete_queue(request.queue_id)
        return DeleteDurableQueueResponse()

    async def UpdateDurableQueue(
        self, request: UpdateDurableQueueRequest, context: grpc.aio.ServicerContext
    ):
        capacity_guard.raise_if_at_capacity(durable_pool=True)

        await authenticate()

        # Validated before it is logged, for the reason given in
        # ConsumeDurableEvents.
        validate_queue_id(request.queue_id)

        if settings.settings.rabbitmq_management_enabled:
            # With the management API switch on, current_filter_groups is
            # ignored: the update diffs against the bindings the broker
            # reports. It is not converted, so it is not validated either. Its
            # count is still logged, so an operator can see which clients send
            # it.
            logger.info(
                "Received update durable queue request for queue %s: "
                "%d new filter group(s), %d current filter group(s) (ignored)",
                request.queue_id,
                len(request.new_filter_groups),
                len(request.current_filter_groups),
            )
            current_filter_groups = []
        else:
            # With the switch off, the update diffs current_filter_groups (the
            # client's record of the queue's filters) against
            # new_filter_groups, so it is converted, which validates it.
            logger.info(
                "Received update durable queue request for queue %s: "
                "%d new filter group(s), %d current filter group(s)",
                request.queue_id,
                len(request.new_filter_groups),
                len(request.current_filter_groups),
            )
            current_filter_groups = convert_to_models(request.current_filter_groups)

        new_filter_groups = convert_to_models(request.new_filter_groups)

        await DurableQueueConsumer.update_queue(
            request.queue_id,
            new_filter_groups,
            current_filter_groups=current_filter_groups,
        )

        return UpdateDurableQueueResponse()

    @staticmethod
    async def _stream_events_from_durable_queue_with_acks(
        generator: AsyncGenerator[EventMessage, None],
    ) -> AsyncGenerator[ConsumeDurableEventsWithAcksResponse, None]:
        async for event_msg in generator:
            response = EventConsumerServicer._build_event_response(
                event_msg,
                ConsumeDurableEventsWithAcksResponse(
                    delivery_tag=event_msg.delivery_tag
                ),
            )
            yield response

    @staticmethod
    async def _listen_for_durable_acks(
        request_iterator: AsyncIterator[ConsumeDurableEventsWithAcksRequest],
        ack_tracker: AckTracker,
    ) -> AsyncGenerator[None, None]:
        """
        Settle client-supplied delivery tags: ack first, then nack.

        The two loops run in that order per request, which is what gives the
        documented precedence for a tag the client put in BOTH fields: the
        ack settles and removes it, so the nack that follows finds nothing
        and is skipped. A nack always requeues -- ack already covers "drop
        and forget" -- and the broker redelivers a requeued message
        immediately, possibly on this same stream. The nack is sent to the
        broker as a reject (``AckTracker.requeue_failed``), so it spends one
        unit of the queue's delivery limit on every supported RabbitMQ
        version, RabbitMQ 4.3 included, where a broker-level nack would not.

        An unknown or already-settled tag raises KeyError out of the
        tracker and is warned about and skipped, on both verbs: one stale
        tag from a client that is behind must not take the stream down.
        KeyError alone is caught here; a dead channel propagates, with the
        tracker already marked by the failing settle, and is mapped to the
        classified ``ConsumerCancelledError`` by the caller.
        """
        async for request in request_iterator:
            for tag in request.ack_delivery_tags:
                try:
                    await ack_tracker.ack(tag)
                except KeyError:
                    logger.warning("Received ack for unknown delivery_tag=%s", tag)

            for tag in request.nack_delivery_tags:
                try:
                    await ack_tracker.requeue_failed(tag)
                except KeyError:
                    logger.warning("Received nack for unknown delivery_tag=%s", tag)
                else:
                    consumer_metrics.record_client_nack()
        # This generator never yields responses — it only settles delivery
        # tags. The empty yield makes it an async generator, so it is an
        # async iterator `merge` can drive.
        return  # pragma: no cover
        yield  # pragma: no cover
