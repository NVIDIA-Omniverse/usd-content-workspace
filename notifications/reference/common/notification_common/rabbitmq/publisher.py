# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import aio_pika
from opentelemetry.semconv._incubating.attributes.messaging_attributes import (
    MESSAGING_MESSAGE_BODY_SIZE,
)
from pydantic import BaseModel, Field
from pydantic_settings import SettingsConfigDict

from notification_common.errors.errors import RabbitmqShutdownError
from notification_common.observability import tracing
from notification_common.rabbitmq import routing
from notification_common.rabbitmq.omni_event import OmniEvent
from notification_common.rabbitmq.publish_failure import (
    failure_detail,
    failure_reason,
)
from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector

logger = logging.getLogger(__name__)


class PublishingResult(BaseModel):
    event: OmniEvent
    success: bool
    reason: str | None = None

    model_config = SettingsConfigDict(arbitrary_types_allowed=True)


class SuccessfulPublishingResult(PublishingResult):
    """
    The broker's exchange accepted the event. It is delivered to whichever
    queues have a binding that matches it at that moment, possibly none: an
    event that no queue subscribes to is still a success.
    """

    success: bool = Field(default=True)


class FailedPublishingResult(PublishingResult):
    success: bool = Field(default=False)


class Publisher(RabbitMQConnector):
    """
    Class for rabbitmq connection and channel pools.

    This module creates an instance, and it is that instance that should be
    imported in other modules.
    """

    async def publish(self, event: OmniEvent) -> PublishingResult:
        """
        Publish events to RabbitMQ using the "events" exchange that
        is declared when the channel is created.

        Each publish runs in a ``publish_event`` span. On success the span gets
        an ``event_published`` event whose only attributes are ``event_type``
        and ``messaging.message.body.size`` (the published body's length in
        bytes), and a DEBUG line names the same two fields. A failure is
        logged at ERROR with the event type, the exception's class and its
        traceback. None of these carries the message, the resource id or the
        principal. The returned ``reason`` keeps the exception's text, because
        it goes back to the caller that sent the event, not to telemetry. Where
        that text would carry an object repr or the broker's address, the
        reason is a fixed message instead: when the broker does not accept the
        event (a nack), when the channel or the connection was closed, when the
        connection to the broker failed, and on an AMQP protocol error.

        If the service is shutting down, the result is a FailedPublishingResult.

        :param event: OmniEvent to publish.
        :return: A SuccessfulPublishingResult when the broker's exchange accepted
                 the event, which is then delivered to whichever queues have a
                 binding that matches it at that moment, possibly none;
                 otherwise a FailedPublishingResult with the reason.
        """
        try:
            if self.closing:
                raise RabbitmqShutdownError()

            async with self.get_channel() as channel:
                if self.closing:
                    raise RabbitmqShutdownError()

                exchange = await self.get_exchange(channel)

                with tracing.trace_operation("publish_event"):
                    body_size = await self._publish(exchange, event)

            _log_published(event, body_size)

            return SuccessfulPublishingResult(event=event)

        except Exception as e:
            logger.exception(
                "Failed to publish an event of type %r: %s",
                event.event_type,
                type(e).__name__,
            )
            return FailedPublishingResult(event=event, reason=failure_reason(e))

    async def batch_publish(
        self,
        events: list[OmniEvent],
    ) -> list[PublishingResult]:
        """
        Publishes a list of events to RabbitMQ sequentially using a single channel.

        Each event is published in its own ``publish_event`` span, with the
        same ``event_published`` span event, DEBUG line and failure logging as
        ``publish``: the event type and the published body size only, never
        the message, the resource id or the principal.

        :param events: List of OmniEvents to publish
        :return: A list of PublishingResult indicating whether publish was successful
                 for each event. Success means that the broker's exchange
                 accepted the event, which is then delivered to whichever
                 queues have a binding that matches it at that moment,
                 possibly none.
        """
        if not events:
            return []

        try:
            if self.closing:
                return [
                    FailedPublishingResult(
                        event=event, reason="Service is shutting down"
                    )
                    for event in events
                ]

            async with self.get_channel() as channel:
                if self.closing:
                    return [
                        FailedPublishingResult(
                            event=event, reason="Service is shutting down"
                        )
                        for event in events
                    ]

                exchange = await self.get_exchange(channel)
                results = []

                for event in events:
                    try:
                        with tracing.trace_operation("publish_event"):
                            body_size = await self._publish(exchange, event)

                        _log_published(event, body_size)

                        results.append(SuccessfulPublishingResult(event=event))

                    except Exception as e:
                        logger.exception(
                            "Failed to publish an event of type %r: %s",
                            event.event_type,
                            type(e).__name__,
                        )
                        results.append(
                            FailedPublishingResult(
                                event=event, reason=failure_reason(e)
                            )
                        )

                return results

        except Exception as e:
            # If we can't get a channel or there's a general failure,
            # mark all events as failed
            logger.exception(
                "Failed to get a channel for a batch publish of %d events: %s",
                len(events),
                type(e).__name__,
            )
            error_message = (
                f"Failed to get channel for batch publish: {failure_detail(e)}"
            )
            return [
                FailedPublishingResult(event=event, reason=error_message)
                for event in events
            ]

    async def _publish(
        self, exchange: aio_pika.abc.AbstractExchange, event: OmniEvent
    ) -> int:
        """
        Publish one event and add its ``event_published`` span event.

        Call it inside the event's ``publish_event`` span. The span event
        carries the event type and the published body's size only.

        :return: The size of the published body, in bytes
        """
        message = self._message(event)
        # An event that no queue is bound for is not a failure, and nothing reads
        # a returned message, so do not have the broker send the whole event back.
        await exchange.publish(
            message=message,
            routing_key=routing.routing_key(event.event_type, event.resource_id),
            mandatory=False,
        )
        body_size = len(message.body)
        tracing.add_current_span_event(
            "event_published",
            **{"event_type": event.event_type, MESSAGING_MESSAGE_BODY_SIZE: body_size},
        )
        return body_size

    @staticmethod
    def _message(event: OmniEvent) -> aio_pika.Message:
        # The queue, not the message, decides what survives a broker restart. A
        # durable stream's queue and the dead-letter queue are quorum queues,
        # which write every message to disk whatever its delivery mode. A
        # non-durable stream promises no persistence, and in its durable classic
        # queue a persistent message only adds a disk write and fsync before the
        # broker confirms the publish. Dead-lettered copies keep this mode, so a
        # classic queue, a dead-letter target included, keeps them only until the
        # broker restarts.
        return aio_pika.Message(
            event.encoded_for_publish(),
            delivery_mode=aio_pika.DeliveryMode.NOT_PERSISTENT,
        )


def _log_published(event: OmniEvent, body_size: int) -> None:
    """Log a published event's type and body size, never its content."""
    logger.debug(
        "Published an event of type %r (%d bytes)", event.event_type, body_size
    )
