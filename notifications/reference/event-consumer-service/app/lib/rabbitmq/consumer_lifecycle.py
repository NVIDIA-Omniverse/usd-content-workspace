# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The start and cleanup of the AMQP consumer behind ``RabbitMQBase``'s streams.

``ConsumerLifecycle`` starts a stream's consumer, cancels it, drains and nacks
its prefetched deliveries, and decides which of those cleanup steps still run
once the consumer is lost. It is a mixin composed into ``RabbitMQBase`` in
``app/lib/rabbitmq/rabbitmq_base.py``, and it reaches its own helpers, the
consumer cancel and the prefetch drain, through ``cls``.
"""

import asyncio
import logging

import aio_pika
from aio_pika.abc import AbstractQueue
from notification_common.observability import safe_exceptions

from app.lib.queue_names import redact_queue_name
from app.lib.rabbitmq import consumer_start
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError

# Lines moved out of rabbitmq_base keep its logger name.
logger = logging.getLogger("app.lib.rabbitmq.rabbitmq_base")


class ConsumerLifecycle:
    """
    The consumer start and cleanup side of ``RabbitMQBase``, which is composed
    from it.

    It reaches its own helpers through ``cls``.
    """

    @staticmethod
    def _should_cancel_consumer(
        consumer_lost_exc: Exception | None,
        channel_dead: bool = False,
    ) -> bool:
        """
        Whether cleanup should still cancel the AMQP consumer.

        Only on a normal exit. Every consumer-lost outcome means the
        broker has already dropped our tag from its own registry --
        that absence is what the liveness check detected, and a dead
        channel takes its consumers with it -- so
        ``basic.cancel`` is a round trip that can only fail, and on a
        reopened RobustChannel it would be a cancel for a tag that
        incarnation never knew.

        :param consumer_lost_exc: The consumer-loss exception that ended
            the stream, or None if it ended for any other reason.
        :param channel_dead: The settle side's verdict, from
            ``AckTracker.channel_dead``. See
            :meth:`_should_nack_outstanding` for why the two detection
            sites are both consulted here.
        """
        if channel_dead:
            return False
        return consumer_lost_exc is None

    @staticmethod
    def _should_nack_outstanding(
        consumer_lost_exc: Exception | None,
        channel_dead: bool = False,
    ) -> bool:
        """
        Whether cleanup should still nack the outstanding deliveries.

        The nacks are futile only where the broker has already disposed
        of those deliveries itself:

        * ``QueueNotFoundError`` -- the queue is gone, and every delivery
          outstanding against it went with it.
        * ``ConsumerCancelledError(channel_closed=True)`` -- the broker
          requeued every unacked delivery when it closed the channel.
          Note this covers the channel that closed and was then reopened
          in place by aio-pika before the poll observed it (the flagship
          ack-timeout kill): ``channel_closed`` is an incarnation
          comparison, so a reopen does not disguise the death, and the
          nacks are correctly skipped rather than aimed at delivery tags
          the dead incarnation took with it.

        A per-consumer ``basic.cancel`` on the SAME channel incarnation
        the consumer was started on (a quorum leader failover, an
        operator cancel) requeues nothing, so those deliveries are still
        ours to nack and must be, or the channel goes back to the pool
        with its prefetch budget permanently burned by unacked ghosts.

        A channel death has TWO possible witnesses, and either one alone
        is conclusive. ``consumer_lost_exc`` is the event side's, written
        inside the consume generator: either the idle liveness poll
        noticed the incarnation was gone, or one of the loop's own broker
        operations on a delivery it holds (the shutdown nack, the aged-ack
        flush, the refusal skip-ack, the unparseable-body skip-ack, the
        authorization-failure nack) came back with a dead-channel error.
        ``channel_dead`` is the settle side's: a client ack/nack went to
        the broker and came back with a dead-channel error, which is what
        happens first whenever the client is settling at the moment of the
        kill. That one arrives via the tracker rather than as a raised
        exception, because it is discovered outside the generator: the
        error travels up through the servicer's ``merge``, which, when the
        generator has a read pending, tears it down by cancelling that
        read -- so ``consumer_lost_exc`` stays None on precisely the path
        where the channel is most certainly dead. The tracker marks itself
        at the failing settle, before any teardown, so the verdict is in
        place when cleanup reads it. Both witnesses land on this one
        predicate so the cleanup decision has a single definition.

        :param consumer_lost_exc: The consumer-loss exception that ended
            the stream, or None if it ended for any other reason.
        :param channel_dead: The settle side's verdict, from
            ``AckTracker.channel_dead``. False for a consume path with no
            client-settle surface, which has only the event-side witness.
        """
        if channel_dead:
            return False
        if consumer_lost_exc is None:
            return True
        if isinstance(consumer_lost_exc, ConsumerCancelledError):
            return not consumer_lost_exc.channel_closed
        return False

    @classmethod
    async def _start_consuming_from_queue(
        cls,
        queue: AbstractQueue,
    ) -> tuple[consumer_start.DeliveryBuffer, str]:
        """
        Initializes message consumption from the given RabbitMQ queue.

        This method sets up an internal buffer, a
        :class:`app.lib.rabbitmq.consumer_start.DeliveryBuffer`, for incoming
        messages from RabbitMQ, defines a callback to populate this buffer,
        and starts the consumption process on the provided RabbitMQ queue.

        We initialize it this way to get the consumer tag, which is
        used to explicitly cancel the consumer.

        Every consume loop starts its consumer here, so this is where a
        stream that ends while its consumer is starting is kept from leaving
        that consumer behind. A cancellation of the caller, at any moment,
        never cancels the ``basic.consume`` RPC: aiormq answers a cancelled
        RPC by closing the whole channel, which would end every other stream
        sharing that pool channel. Instead, ``CancelledError`` propagates to
        the caller at once and unwrapped, while the RPC runs to completion in
        its own task. The consumer it registers then belongs to
        :func:`app.lib.rabbitmq.consumer_start.reclaim_after_cancel`, which
        cancels it and then nacks with requeue whatever it buffered. So a
        caller that gets ``CancelledError`` from here holds no consumer tag
        and has no consumer to cancel itself. An exception raised by
        ``queue.consume`` propagates unchanged.

        Once the buffer has been drained by ``_nack_prefetched_messages``,
        which seals it first, the callback nacks with requeue each delivery
        that still arrives instead of buffering it, so no delivery is left in
        a buffer nothing reads and none is settled twice. A failed nack is
        logged and dropped, like a failed nack in the drain; on a dead channel
        the broker has requeued the delivery itself.
        """
        messages_queue = consumer_start.DeliveryBuffer()

        async def callback(message: aio_pika.abc.AbstractIncomingMessage):
            # The seal check and the put run with no await between them, so a
            # delivery is either in the buffer before the drain starts or
            # never enters it. The buffer is unbounded, so put_nowait cannot
            # raise QueueFull.
            if not messages_queue.sealed:
                messages_queue.put_nowait(message)
                return
            # noinspection PyBroadException
            try:
                await message.nack(requeue=True)
            except Exception as exc:
                safe_exceptions.log_exception(
                    logger,
                    logging.ERROR,
                    "Failed to nack a delivery that arrived after its buffer "
                    "was drained",
                    exc=exc,
                )

        # The consumer acknowledgement timeout is NOT set here. RabbitMQ
        # accepts it only as a queue argument, as the `consumer-timeout`
        # policy key, or in the server config -- a basic.consume argument
        # is silently ignored, so passing it here bought nothing while
        # reading as if hung clients were bounded. The chart's queue-policy
        # hook carries the real lever
        # (policyHook.policy.definition.consumerTimeoutMs).
        start = asyncio.create_task(queue.consume(callback))
        try:
            # A shielded wait: cancelling this caller cancels only the wait,
            # never the start. asyncio.wait rather than asyncio.shield
            # because, from Python 3.14, a shield whose caller was cancelled
            # reports a later failure of the start to the loop's exception
            # handler as unhandled, although the reclaim handles it.
            await asyncio.wait((start,))
        except asyncio.CancelledError:
            # Handed off, never awaited here: under anyio the cancellation
            # would be delivered again at the first await.
            consumer_start.reclaim_after_cancel(
                start,
                queue,
                messages_queue,
                cancel_consumer=cls._cancel_queue_consumer,
                nack_prefetched=cls._nack_prefetched_messages,
            )
            raise
        # Raises the start's own exception, unchanged, if it failed.
        return messages_queue, start.result()

    @staticmethod
    async def _cancel_queue_consumer(consumer_tag: str, queue: AbstractQueue):
        """
        Cancel the consumer for the given queue using the provided consumer tag.
        """
        # Both lines name the queue and both run on non-durable streams,
        # whose name embeds the reconnect token, so the redacted form is
        # what is written down.
        log_name = redact_queue_name(queue.name)

        # noinspection PyBroadException
        try:
            await queue.cancel(consumer_tag)
            logger.debug(
                f"Successfully cancelled consumer '{consumer_tag}' on '{log_name}'"
            )
        except Exception as exc:
            safe_exceptions.log_exception(
                logger,
                logging.ERROR,
                "Failed to cancel consumer on queue '%s'",
                log_name,
                exc=exc,
            )

    @staticmethod
    async def _nack_prefetched_messages(
        messages_queue: consumer_start.DeliveryBuffer,
    ):
        """
        Seal the buffer, then drain and nack all remaining prefetched messages.

        This ensures that messages which were prefetched by RabbitMQ but not
        yet processed are properly nacked and requeued. The seal comes first,
        so a delivery that reaches the consumer's callback after this point is
        nacked by the callback rather than left in a buffer nothing reads (see
        :class:`app.lib.rabbitmq.consumer_start.DeliveryBuffer`). So a caller
        must first have cancelled the consumer, or know that the broker has
        dropped it: a drain while the consumer is still registered would have
        each later delivery nacked and redelivered to it again.

        :param messages_queue: The buffer that holds the prefetched messages
        """
        messages_queue.seal()
        while not messages_queue.empty():
            # noinspection PyBroadException
            try:
                message = messages_queue.get_nowait()
                # noinspection PyUnresolvedReferences
                await message.nack(requeue=True)
            except asyncio.QueueEmpty:
                break
            except Exception as exc:
                safe_exceptions.log_exception(
                    logger, logging.ERROR, "Failed to nack prefetched message", exc=exc
                )
