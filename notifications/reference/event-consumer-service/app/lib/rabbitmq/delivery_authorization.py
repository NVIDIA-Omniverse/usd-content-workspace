# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The per-delivery parse and authorization step of ``RabbitMQBase``'s loops.

``DeliveryAuthorization`` parses one delivery's body and runs the stream's
authorization check on it, skip-acking a body it cannot parse or an event the
check refuses. It is a mixin composed into ``RabbitMQBase`` in
``app/lib/rabbitmq/rabbitmq_base.py``, and it reaches its sibling helpers, the
consumer cancel and the prefetch drain, through ``cls``.
"""

import logging
from typing import Awaitable, Callable

from aio_pika.abc import AbstractQueue

from app.lib.models.event_message import UNPARSEABLE_BODY_EXC, EventMessage
from app.lib.queue_names import redact_queue_name
from app.lib.rabbitmq import consumer_start

# Lines moved out of rabbitmq_base keep its logger name, the name operators and
# the runbook filter the unparseable-body warning on.
logger = logging.getLogger("app.lib.rabbitmq.rabbitmq_base")


class DeliveryAuthorization:
    """
    The delivery parse and authorization side of ``RabbitMQBase``, which is
    composed from it.

    It reaches its sibling helpers through ``cls``.
    """

    @classmethod
    async def _parse_and_authorize(
        cls,
        message,
        authz_check: Callable[[dict], Awaitable[bool]],
        consumer_tag: str,
        queue: AbstractQueue,
        messages_queue: consumer_start.DeliveryBuffer,
        *,
        on_denied: Callable[[str | None], None] | None = None,
    ) -> EventMessage | None:
        """
        Parse a raw RabbitMQ message and run the authorization check.

        Returns an EventMessage if the message parsed and is authorized, or
        None if it was skipped and already acked: either the authorization
        check refused it, or its body is not a UTF-8 JSON object. Either
        way the calling loop moves on to the next delivery and the stream
        continues.

        There are two guards, and each covers exactly one step.

        The parse guard covers only ``EventMessage.from_body``. A body it
        cannot parse (any member of ``UNPARSEABLE_BODY_EXC``) is skip-acked
        on both queue kinds -- never requeued, which would redeliver it to
        the same failure, and never rejected into the dead-letter queue,
        where no retry or replay could make it parse either. One WARNING
        naming the queue, the body's size and the exception class is
        written after the ack succeeds, so a line means the delivery left
        the queue. Only the class name is kept, and the ack runs outside
        the ``except`` block: an ack raised inside it would chain the parse
        error as its ``__context__``, and that error's message and
        attributes can carry the body into tracebacks and spans. The body
        itself is never logged.

        The authorization guard covers only the authorization check. When
        it raises, the message is nacked, the consumer is cancelled, the
        buffer is sealed and its prefetched messages are nacked (see
        ``_nack_prefetched_messages``), and the check's exception is
        re-raised.

        Both skip-acks run outside their guards, so a failed skip-ack is
        neither a parse failure nor an authorization failure: it escapes as
        itself, untouched by either branch, and no WARNING or ``on_denied``
        call is made for it. A dead-channel error from either skip-ack or
        from the authorization-failure branch's own nack (see
        ``DEAD_CHANNEL_EXC``) reaches the calling consume loop, which
        records it as consumer loss.

        ``on_denied``, when given, is called once with the refused event's
        ``event_type`` after its skip-ack succeeds, which is the moment the
        event has left the queue for good. It is not called for an allowed
        event, for a body that cannot be parsed, when the authorization
        check raises, or when the skip-ack raises: the broker then requeues
        the delivery and its next delivery is decided again, so a refusal
        is reported exactly once. It is given the event type only, never
        the resource id. It must not raise and must not block, because it
        runs inside the consume loop. The durable consumer passes it to
        report refusals; the non-durable consumer passes nothing.
        """
        try:
            event_message = EventMessage.from_body(message.body)
        except UNPARSEABLE_BODY_EXC as exc:
            parse_error = type(exc).__name__
        else:
            parse_error = None

        if parse_error is not None:
            await message.ack()
            logger.warning(
                "Dropped a delivery whose body is not a UTF-8 JSON object: "
                "queue=%s body_bytes=%d error=%s",
                redact_queue_name(queue.name),
                len(message.body),
                parse_error,
            )
            return None

        try:
            authorized = await authz_check(event_message.message)
        except Exception:
            await message.nack(requeue=True)
            await cls._cancel_queue_consumer(consumer_tag, queue)
            await cls._nack_prefetched_messages(messages_queue)
            raise

        if not authorized:
            await message.ack()
            # No resource id: it can be a storage path, which stays out of
            # telemetry.
            logger.debug(
                "Event skipped due to authorization: event_type=%s",
                event_message.message.get("event_type"),
            )
            if on_denied is not None:
                on_denied(event_message.message.get("event_type"))
            return None

        return event_message
