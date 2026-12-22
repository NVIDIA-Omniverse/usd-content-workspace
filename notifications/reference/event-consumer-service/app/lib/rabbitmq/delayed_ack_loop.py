# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The server-delayed-ack consume loop of ``RabbitMQBase``.

``DelayedAckLoop`` yields each authorized event at once and acks it to the
broker after ``server_ack_delay_seconds``, returning what is still unacked when
the stream ends. It is a mixin composed into ``RabbitMQBase`` in
``app/lib/rabbitmq/rabbitmq_base.py``, and it reaches ``connector`` and its
sibling helpers through ``cls``.
"""

import asyncio
import logging
import time
from typing import AsyncGenerator, Awaitable, Callable

from aio_pika.abc import AbstractQueue
from notification_common.observability import safe_exceptions

from app.config import settings
from app.lib.models.event_message import EventMessage
from app.lib.queue_names import redact_queue_name
from app.lib.rabbitmq import consumer_start
from app.lib.rabbitmq.ack_tracker import DEAD_CHANNEL_EXC, requeue_as_failed
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError

# Lines moved out of rabbitmq_base keep its logger name.
logger = logging.getLogger("app.lib.rabbitmq.rabbitmq_base")


class DelayedAckLoop:
    """
    The server-delayed-ack consume loop of ``RabbitMQBase``, which is composed
    from it.

    It reaches that class's ``connector`` and its sibling helpers through
    ``cls``.
    """

    @classmethod
    async def _consume_with_delayed_acks(
        cls,
        queue: AbstractQueue,
        authz_check: Callable[[dict], Awaitable[bool]],
        on_cleanup_complete: Callable[[], Awaitable[None]] | None = None,
        *,
        on_denied: Callable[[str | None], None] | None = None,
    ) -> AsyncGenerator[EventMessage, None]:
        """
        Consume events from a RabbitMQ queue with delayed acking.

        Instead of acking messages immediately (which risks losing a
        message if the client connection drops before the message
        reaches the client), this method delays the ack by
        ``server_ack_delay_seconds``. This gives the TCP stack time to
        deliver the message to the client before we tell RabbitMQ
        the message is done.

        **How it works:**

        Messages are yielded to the caller immediately, but the
        underlying RabbitMQ ack is deferred. Two mechanisms ensure
        every message eventually gets acked:

        1. **Pre-message flush** — Before processing each new
           message from the queue, any previously yielded messages
           whose delay has elapsed are acked.

        2. **Debounced idle timer** — After each message is yielded,
           a background task is scheduled to fire after
           ``server_ack_delay_seconds + 5s``. If another message arrives
           before the timer fires, the timer is cancelled and
           rescheduled (debounced). This handles the "last message
           before a quiet period" case — when no new messages
           arrive to trigger the pre-message flush.

        On disconnect or shutdown, all un-acked messages go back to
        RabbitMQ for redelivery, unless the channel is already known dead,
        in which case the broker has requeued them itself and the returns
        are skipped. The yielded messages not yet acked by the delayed
        flush, including any whose delay has passed but that no flush has
        reached, are requeued as failed (``requeue_as_failed``), each
        spending one unit of a durable queue's delivery limit; the
        prefetched ones never yielded are released with a nack, which on
        RabbitMQ 4.3 and later spends nothing.

        :param queue: The queue to consume from
        :param authz_check: Callable that takes the message dict and
                            returns True if the user is authorized
        :param on_denied: Optional callback given the event type of each
                          refused event once its skip-ack succeeds; see
                          ``_parse_and_authorize``
        The ack delay is controlled by the ``server_ack_delay_seconds``
        setting.
        """
        # Messages waiting to be acked: (raw_message, yielded_at_time)
        pending_acks: list[tuple] = []
        idle_timer_task: asyncio.Task | None = None
        # Initialize before the try block so the finally can run even
        # if _start_consuming_from_queue raises. on_cleanup_complete
        # MUST run on every exit path so the caller's pool-channel
        # release fires; otherwise the pool checkout leaks.
        #
        # consumer_tag is still None at the cleanup's guard when the
        # start failed or was cancelled. A consumer that a cancelled start
        # registers late belongs to the reclaim that
        # _start_consuming_from_queue hands it to, so None there means
        # there is nothing for this loop to cancel or nack.
        messages_queue: consumer_start.DeliveryBuffer | None = None
        consumer_tag: str | None = None
        # Set when the stream ends because the AMQP consumer itself died:
        # either the idle liveness poll classified the loss, or one of the
        # loop's own broker operations on a delivery it holds failed with a
        # dead-channel error. Written only by the loop, in its two `except`
        # handlers below, before its `finally` schedules the cleanup. The
        # exception is kept rather than a bare flag because it carries the
        # channel state observed at DETECTION time, which is what decides
        # the cleanup path (see _cleanup).
        consumer_lost_exc: Exception | None = None

        async def _ack_aged_messages():
            """
            Ack all pending messages older than the configured delay.

            Each message is popped before its ack, so two overlapping
            flushes (the loop's and the idle timer's) never ack the same
            delivery tag. A failed ack is logged and the flush moves on,
            EXCEPT a dead-channel error: that one propagates, because it
            says the channel is gone rather than that one ack failed, and
            every remaining ack would fail the same way. The caller decides
            what it means -- see the loop's dead-channel handler and
            ``_idle_timer_callback``.
            """
            now = time.monotonic()
            cutoff = now - settings.settings.server_ack_delay_seconds
            while pending_acks and pending_acks[0][1] <= cutoff:
                msg, _ = pending_acks.pop(0)
                try:
                    await msg.ack()
                except DEAD_CHANNEL_EXC:
                    raise
                except Exception as exc:
                    safe_exceptions.log_exception(
                        logger, logging.ERROR, "Failed to ack aged message", exc=exc
                    )

        async def _idle_timer_callback():
            """
            Fires after a quiet period to ack any remaining
            messages. This is the fallback for when no new
            messages arrive to trigger the pre-message flush.

            A dead-channel error from the flush ends the timer and nothing
            else. The timer is a background task: it cannot end the stream
            and does not write ``consumer_lost_exc``. The loop's next own
            broker operation or its idle liveness poll finds the same dead
            channel and ends the stream.
            """
            try:
                await asyncio.sleep(settings.settings.server_ack_delay_seconds + 5)
                await _ack_aged_messages()
            except asyncio.CancelledError:
                pass
            except DEAD_CHANNEL_EXC:
                logger.debug(
                    "Idle ack flush found the channel dead for queue %s; "
                    "the consume loop ends the stream",
                    redact_queue_name(queue.name),
                )

        def _reset_idle_timer():
            """Cancel the existing idle timer and start a new one."""
            nonlocal idle_timer_task
            if idle_timer_task is not None:
                idle_timer_task.cancel()
            idle_timer_task = asyncio.create_task(_idle_timer_callback())

        async def _nack_pending():
            """Requeue all yielded, un-acked messages as failed at stream end."""
            for msg, _ in pending_acks:
                try:
                    await requeue_as_failed(msg)
                except Exception as exc:
                    safe_exceptions.log_exception(
                        logger,
                        logging.ERROR,
                        "Failed to nack pending message during cleanup",
                        exc=exc,
                    )
            pending_acks.clear()

        try:
            messages_queue, consumer_tag = await cls._start_consuming_from_queue(queue)
            # Pin the channel incarnation the consumer is attached to,
            # with no await in between, so the liveness poll can tell a
            # channel that died and reopened from one that never died.
            started_incarnation = cls._channel_incarnation(queue)
            while True:
                if cls.connector.closing:
                    return

                try:
                    message = await cls._next_message(
                        messages_queue, queue, consumer_tag, started_incarnation
                    )
                except cls._CONSUMER_LOST_EXC as exc:
                    # A shutdown that lands mid-classification is a
                    # clean end, not a consumer-loss error -- surfacing
                    # one would turn an ordinary pod shutdown into a
                    # spurious INTERNAL for the client. Mirrors the
                    # `except Exception` handler below; the dead-channel
                    # handler there records its verdict even on a
                    # shutdown, for the reason given at it.
                    if cls.connector.closing:
                        return
                    consumer_lost_exc = exc
                    raise

                if message is None:
                    # The connector went into shutdown while idle.
                    return

                try:
                    if cls.connector.closing:
                        await message.nack(requeue=True)
                        return

                    # Flush any messages whose delay has elapsed
                    await _ack_aged_messages()

                    event_message = await cls._parse_and_authorize(
                        message,
                        authz_check,
                        consumer_tag,
                        queue,
                        messages_queue,
                        on_denied=on_denied,
                    )
                    if event_message is None:
                        continue

                    # Track the message for delayed acking
                    pending_acks.append((message, time.monotonic()))
                    yield event_message

                    # Reset the idle timer after each yielded message
                    _reset_idle_timer()

                except DEAD_CHANNEL_EXC as exc:
                    # One of the loop's own broker operations on a delivery
                    # it holds -- the shutdown nack, the aged-ack flush, the
                    # refusal skip-ack, the unparseable-body skip-ack, or
                    # the authorization-failure nack -- found the channel
                    # dead. Those deliveries arrived on the consumer's own
                    # channel, so this is direct evidence the consumer's
                    # incarnation is gone: the broker requeued its
                    # deliveries and dropped the consumer. It is recorded as
                    # consumer loss so the cleanup narrows, and the stream
                    # ends with the same reconnect guidance as every other
                    # dead-channel path. No queue-existence check is made
                    # first; a deleted queue surfaces as NOT_FOUND on the
                    # reconnect.
                    #
                    # The verdict is recorded BEFORE the shutdown check, the
                    # opposite of the liveness handler above. That handler's
                    # classification can be produced by the shutdown itself,
                    # so on a shutdown it is not evidence of anything. A
                    # dead-channel error proves the channel is gone whatever
                    # the reason the stream is ending, so the futile cancel
                    # and returns are skipped either way; only the client-
                    # facing error is withheld on a shutdown.
                    consumer_lost_exc = ConsumerCancelledError(
                        queue.name, channel_closed=True
                    )
                    if cls.connector.closing:
                        return
                    raise consumer_lost_exc from exc

                except Exception:
                    if cls.connector.closing:
                        return
                    raise

                if cls.connector.closing:
                    return
        finally:
            # Cancel the idle timer if running
            if idle_timer_task is not None:
                idle_timer_task.cancel()

            # Cancel the consumer before the returns. If we return first,
            # RabbitMQ requeues the message then immediately
            # re-delivers it to our still-active consumer. The prefetch
            # drain seals the buffer before it nacks, so a delivery sent
            # just ahead of the CancelOk that reaches the callback after
            # the drain is nacked by the callback (see DeliveryBuffer).
            #
            # Runs in a background task to ensure completion. There
            # is a race condition where requests end before cleanup
            # calls can be completed, so asyncio.create_task
            # guarantees the coroutine runs to completion
            # independently.
            #
            # When the consumer itself was lost -- the liveness poll
            # classified the loss, or one of the loop's own broker
            # operations found the channel dead -- the cleanup narrows to
            # the steps that can still do something. The cancel is
            # always futile -- the broker has already dropped our tag
            # from its registry -- so it is skipped on every
            # consumer-lost path. The returns are skipped only where the
            # broker has already disposed of the deliveries itself: on
            # a channel close (it requeues them) or a deleted queue
            # (they died with it). A per-consumer cancel on the SAME
            # channel incarnation requeues nothing, so those returns DO
            # run.
            # on_cleanup_complete still runs, so the channel is released
            # on every path.
            async def _cleanup():
                try:
                    if consumer_tag is not None:
                        if cls._should_cancel_consumer(consumer_lost_exc):
                            await cls._cancel_queue_consumer(consumer_tag, queue)
                        if cls._should_nack_outstanding(consumer_lost_exc):
                            await _nack_pending()
                            await cls._nack_prefetched_messages(messages_queue)
                finally:
                    if on_cleanup_complete:
                        await on_cleanup_complete()

            asyncio.create_task(_cleanup())
