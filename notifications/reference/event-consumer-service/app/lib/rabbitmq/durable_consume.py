# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The durable consume paths of ``DurableQueueConsumer``.

``DurableConsume`` holds the two durable consume paths (server-delayed acks
and client acks), the REST pre-flight ``authorize_consume``, and the stream's
refusal signal: its refusal reporter and its connect-time storage grant check.
It is a mixin composed into ``DurableQueueConsumer`` in
``app/lib/rabbitmq/durable_queue_consumer.py``.
"""

import asyncio
import logging
from typing import AsyncGenerator

from notification_common.config.common_settings import common_settings

from app.config import settings
from app.lib.models.event_message import EventMessage
from app.lib.permissions import permissions
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.durable_denials import (
    DurableDenialReporter,
    check_storage_grants,
)
from app.lib.queue_ids import validate_queue_id

# Lines moved out of durable_queue_consumer keep its logger name, the name
# operators filter the durable consumer's lines on.
logger = logging.getLogger("app.lib.rabbitmq.durable_queue_consumer")

# Names the consumer in a durable stream's refusal log lines when its principal
# cannot be resolved, for whatever reason; the stream opens anyway.
UNRESOLVED_PRINCIPAL = "unresolved"


class DurableConsume:
    """
    The consume side of ``DurableQueueConsumer``, which is composed from it.

    It reaches that class's validating ``get_queue`` and
    ``_resolve_principal``, and ``RabbitMQBase``'s ``connector`` and consume
    loops, through ``cls``.
    """

    @classmethod
    async def consume(cls, queue_id: str) -> AsyncGenerator[EventMessage, None]:
        """
        Consume from a durable queue with server-side delayed acking.

        Messages are acked to RabbitMQ after a short delay, giving the
        TCP stack time to deliver them to the client before the broker
        considers them done.

        :param queue_id: The "queue_id" returned from #create_durable_queue.
        :return: async generator of EventMessages
        """
        # The id is validated before the gate so the check names a well-formed
        # queue, and the gate runs before the channel checkout, so a refusal
        # (or a cancel during the permission round trip) leaves nothing to
        # return.
        validate_queue_id(queue_id)
        await permissions.raise_if_cant_consume_durable(queue_id)

        principal = await cls._principal_for_denial_signal()

        channel = await cls.connector.get_channel_direct(durable_pool=True)
        # The set_qos / get_queue calls between checkout and the
        # consumer's own try/finally are unprotected and can fail
        # (broker error, queue not found, gRPC stream cancelled).
        # Without this guard the pool checkout leaks with
        # client_count=1 forever.
        try:
            await channel.set_qos(
                prefetch_count=settings.settings.durable_consumer_prefetch_count
            )
            queue = await cls.get_queue(channel, queue_id)
        except BaseException:
            await cls.connector.return_channel(channel)
            raise

        logger.debug(f"Consuming from queue {queue.name} with delayed acks")

        async def _return_channel():
            await cls.connector.return_channel(channel)

        reporter = cls._denial_reporter(queue_id, principal)
        consumer = cls._consume_with_delayed_acks(
            queue,
            permissions.can_consume_durable_queue_event,
            on_cleanup_complete=_return_channel,
            on_denied=reporter.record if reporter is not None else None,
        )
        check_task = None
        try:
            check_task = cls._start_grant_check(queue_id, queue.name, principal)
            async for message in consumer:
                yield message
        finally:
            try:
                await consumer.aclose()
            finally:
                cls._stop_denial_signal(reporter, check_task)

    @classmethod
    async def consume_with_acks(
        cls, queue_id: str
    ) -> tuple[AsyncGenerator[EventMessage, None], AckTracker]:
        """
        Consume from a durable queue with client ack support.

        Returns a tuple of (event generator, ack tracker). Messages are
        not acked to RabbitMQ until the client explicitly acks them via
        the ack tracker. On disconnect, unacked messages are returned to
        RabbitMQ for redelivery as failed deliveries, each spending one unit
        of the queue's delivery limit (see ``AckTracker.requeue_all_failed``).

        :param queue_id: The "queue_id" returned from #create_durable_queue.
        :return: (async generator of EventMessages, AckTracker instance)
        """
        # Validated, then gated, before the channel checkout, as in consume.
        validate_queue_id(queue_id)
        await permissions.raise_if_cant_consume_durable(queue_id)

        # Resolved here, in the eager section, while the request's credential
        # is in hand; the reporter and the check are built inside
        # _generator(), whose finally is what tears them down.
        principal = await cls._principal_for_denial_signal()

        ack_tracker = AckTracker()
        channel = await cls.connector.get_channel_direct(durable_pool=True)

        # Override the channel's prefetch count. The same
        # durable_consumer_prefetch_count setting governs BOTH durable
        # consume paths (this with-acks path and the server-delayed-ack
        # consume path). Pool channels default to 500, but a lower
        # prefetch creates backpressure and limits the blast radius of a
        # disconnect: fewer in-flight messages to nack/redeliver, which
        # keeps quorum x-delivery-count churn clear of the delivery-limit.
        try:
            await channel.set_qos(
                prefetch_count=settings.settings.durable_consumer_prefetch_count
            )
            queue = await cls.get_queue(channel, queue_id)
        except BaseException:
            await cls.connector.return_channel(channel)
            raise

        logger.debug(f"Consuming from queue {queue.name} with client acks")

        async def _generator() -> AsyncGenerator[EventMessage, None]:
            async def _return_channel():
                await cls.connector.return_channel(channel)

            reporter = cls._denial_reporter(queue_id, principal)
            consumer = cls._consume_with_client_acks(
                queue,
                permissions.can_consume_durable_queue_event,
                ack_tracker,
                on_cleanup_complete=_return_channel,
                on_denied=reporter.record if reporter is not None else None,
            )
            check_task = None
            try:
                check_task = cls._start_grant_check(queue_id, queue.name, principal)
                async for message in consumer:
                    yield message
            finally:
                try:
                    await consumer.aclose()
                finally:
                    cls._stop_denial_signal(reporter, check_task)

        return _generator(), ack_tracker

    @classmethod
    async def authorize_consume(cls, queue_id: str) -> None:
        """
        Answer a durable consume's refusals before its stream opens.

        The REST durable stream calls this before it starts its response,
        because once an SSE response has started its status is 200 and a
        refusal can only arrive as an in-stream ``error`` event. It runs the
        same steps ``consume`` starts with, in the order that keeps a refused
        caller from learning anything about the queue:

        1. the id is validated;
        2. the consume gate runs, before anything looks at the broker, so a
           refused caller is refused whether or not the queue exists;
        3. only then is the queue looked up, so a permitted caller naming a
           missing queue gets ``QueueNotFoundError`` before the stream opens.

        ``consume`` still runs its own gate, because it is the gRPC path's
        only one; on the REST path that second check is answered from the
        permission cache this one just filled.

        :param queue_id: The client-supplied durable queue id.

        :raises UnprocessableError: If the id fails ``QUEUE_ID_PATTERN``.
        :raises AuthorizationError: If the caller may not consume from the queue.
        :raises QueueNotFoundError: If no queue has this id.
        """
        validate_queue_id(queue_id)
        await permissions.raise_if_cant_consume_durable(queue_id)

        async with cls.connector.get_channel(durable_pool=True) as channel:
            await cls.get_queue(channel, queue_id)

    @classmethod
    async def _principal_for_denial_signal(cls) -> str | None:
        """
        The consuming principal for the stream's refusal reporting, or None
        when permissions are off and nothing is reported.
        """
        if not common_settings.permissions_enabled:
            return None
        return await cls._resolve_consumer_principal()

    @classmethod
    async def _resolve_consumer_principal(cls) -> str:
        """
        Name the principal consuming a durable queue, without raising.

        The name only labels the stream's refusal log lines, so it must not
        change whether or how the stream opens. Any failure to produce it --
        an ``AuthenticationError`` because the credential can no longer be
        resolved, or an error from the token decoder on a cache miss, such as
        a user-info service that is unreachable -- gives ``unresolved`` and
        one DEBUG line naming the exception class. Only cancellation
        propagates. The entry point has already authenticated the stream, so
        on the ordinary path this is the cached read ``_resolve_principal``
        describes.

        :return: The principal id, ``authn-disabled`` when authentication is
            off, or ``unresolved``.
        """
        try:
            return await cls._resolve_principal()
        except Exception as exc:
            logger.debug(
                "Could not name the principal consuming a durable queue; its "
                "refusal log lines say %s: %s",
                UNRESOLVED_PRINCIPAL,
                type(exc).__name__,
            )
            return UNRESOLVED_PRINCIPAL

    @staticmethod
    def _denial_reporter(
        queue_id: str, principal: str | None
    ) -> DurableDenialReporter | None:
        """
        The stream's refusal reporter, or None when there is nothing to report
        (``principal`` is None because permissions are off).
        """
        if principal is None:
            return None
        return DurableDenialReporter(queue_id, principal)

    @staticmethod
    def _start_grant_check(
        queue_id: str, queue_name: str, principal: str | None
    ) -> asyncio.Task | None:
        """
        Start the connect-time storage grant check in the background, or
        return None when permissions are off.

        A background task, so the check -- which may read the queue's bindings
        through the management API -- never delays the stream or holds its
        pool channel. It is created inside the stream, so it carries the
        stream's credential, and the stream's ``finally`` cancels it.
        """
        if principal is None:
            return None
        return asyncio.create_task(
            check_storage_grants(queue_id, queue_name, principal),
            name=f"durable-grant-check:{queue_id}",
        )

    @staticmethod
    def _stop_denial_signal(
        reporter: DurableDenialReporter | None, check_task: asyncio.Task | None
    ) -> None:
        """
        End the stream's refusal reporting: log every refusal still held and
        cancel the grant check if it is still running. Called from the stream's
        ``finally`` after the consume loop has closed, so no refusal arrives
        after it; neither step raises.
        """
        if reporter is not None:
            reporter.close()
        if check_task is not None:
            check_task.cancel()
