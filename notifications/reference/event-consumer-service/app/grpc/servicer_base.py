# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The servicer's shared base: dead-channel classification and event responses.

``EventConsumerServicerBase`` holds the helpers the RPC mixins share.
``EventConsumerServicer`` is composed over it, through ``NonDurableEventsRpc``
and ``DeadLetteredEventsRpc``.
"""

from contextlib import asynccontextmanager

from app.grpc.grpc_helpers import convert_to_event_proto
from app.lib.models.event_message import EventMessage
from app.lib.rabbitmq.ack_tracker import DEAD_CHANNEL_EXC
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from app.lib.observability.consumer_metrics import consumer_metrics
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeDurableEventsResponse,
    ConsumeDurableEventsWithAcksResponse,
    ConsumeNonDurableEventsResponse,
)
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2_grpc import (
    EventConsumerServiceServicer,
)


class EventConsumerServicerBase(EventConsumerServiceServicer):

    @staticmethod
    @asynccontextmanager
    async def _dead_channel_mapped(queue_name: str):
        """
        Classify a dead channel raised out of a broker-op-and-events merge.

        All three bidi streams of the servicer have the same shape: an
        event-producing generator merged with a loop that issues
        client-driven operations against the broker. That operation --
        settling a delivery tag on the two ack surfaces, rebinding the
        queue on the non-durable filter-update surface -- fails inside the
        merge when the broker has killed the consumer's channel, and it
        fails ahead of the event side, which only notices the loss on its
        next idle liveness poll or its next own broker operation. So the
        merged side wins the race. This wrapper turns that raw
        dead-channel error into ``ConsumerCancelledError`` for the CLIENT, so
        the stream ends with "Internal Server Error: The broker cancelled
        this stream's consumer. Reconnect to resume consuming." instead of
        a bare INTERNAL "Internal Server Error" -- same prefix, but with
        the actionable tail that says what to do about it.
        ``channel_closed=True`` is a statement of fact: every mapped class
        means the channel incarnation the consumer was started on is gone.

        It is classification only. The raise never reaches the consume
        generator, so it gives the generator's cleanup nothing; where the
        cleanup has a dead-channel verdict, it comes from the failing
        broker call itself. On the two ack surfaces, a client settle that
        fails on a dead channel marks the stream's tracker (see
        ``AckTracker.ack``, ``AckTracker.requeue_failed`` and
        ``AckTracker.nack``) before ``merge`` tears the event side down. A
        broker operation of the consume loop's own that fails that way
        records ``consumer_lost_exc`` inside the generator before its
        cleanup is scheduled, and ends the stream with
        ``ConsumerCancelledError`` already, so it passes through here
        unmapped. A filter-update rebind that fails on the non-durable
        surface records no verdict for the cleanup.

        ONLY the classes in ``DEAD_CHANNEL_EXC`` (the dead-channel and
        closed-connection families) are mapped, so a genuine internal bug
        still surfaces as itself.

        :param queue_name: The BROKER queue name, for the error's log-only
            ``internal_message``. Pass it raw: ``ConsumerCancelledError``
            redacts it, so a durable name still correlates with the
            broker-side log lines around it by carrying the same spelling,
            while a non-durable name does not repeat the reconnect token it
            embeds.
        """
        try:
            yield
        except DEAD_CHANNEL_EXC as exc:
            raise ConsumerCancelledError(queue_name, channel_closed=True) from exc

    @staticmethod
    def _build_event_response(
        event_msg: EventMessage,
        response: (
            ConsumeDurableEventsResponse
            | ConsumeDurableEventsWithAcksResponse
            | ConsumeNonDurableEventsResponse
        ),
    ) -> (
        ConsumeDurableEventsResponse
        | ConsumeDurableEventsWithAcksResponse
        | ConsumeNonDurableEventsResponse
    ):
        """
        Builds a response from an event message, and includes metrics tracking.

        Args:
            event_msg: The event message to process
            response: The response object to populate with the event

        Returns:
            The response object with the processed event
        """
        try:
            event_proto = convert_to_event_proto(event_msg.message)
            response.events.append(event_proto)

            consumer_metrics.record_event_processing_success(event_msg)
            return response

        except Exception:
            consumer_metrics.record_event_processing_failure(event_msg)
            raise
