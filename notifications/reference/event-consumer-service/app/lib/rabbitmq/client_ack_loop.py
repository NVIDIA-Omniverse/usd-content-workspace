# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The client-ack consume loop of ``RabbitMQBase``.

``ClientAckLoop`` yields each authorized event tracked in an ``AckTracker``
for the client to settle, and returns what is still unsettled when the stream
ends. It is a mixin composed into ``RabbitMQBase`` in
``app/lib/rabbitmq/rabbitmq_base.py``, and it reaches ``connector`` and its
sibling helpers through ``cls``.
"""

import asyncio
from typing import AsyncGenerator, Awaitable, Callable

from aio_pika.abc import AbstractQueue

from app.lib.models.event_message import EventMessage
from app.lib.rabbitmq import consumer_start
from app.lib.rabbitmq.ack_tracker import DEAD_CHANNEL_EXC, AckTracker
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError


class ClientAckLoop:
    """
    The client-ack consume loop of ``RabbitMQBase``, which is composed from it.

    It reaches that class's ``connector`` and its sibling helpers through
    ``cls``.
    """

    @classmethod
    async def _consume_with_client_acks(
        cls,
        queue: AbstractQueue,
        authz_check: Callable[[dict], Awaitable[bool]],
        ack_tracker: AckTracker,
        on_cleanup_complete: Callable[[], Awaitable[None]] | None = None,
        *,
        on_denied: Callable[[str | None], None] | None = None,
    ) -> AsyncGenerator[EventMessage, None]:
        """
        Consume events from a RabbitMQ queue without auto-acking.

        Messages are tracked in the ack_tracker and must be explicitly
        acked by the client. On disconnect or shutdown, all unacked
        messages go back to RabbitMQ for redelivery, unless the channel is
        already known dead, in which case the broker has requeued them
        itself and the returns are skipped. The deliveries the client held
        are requeued as failed (``AckTracker.requeue_all_failed``), each
        spending one unit of its delivery limit; the prefetched ones it never
        received are released with a nack, which on RabbitMQ 4.3 and later
        spends nothing.

        :param queue: The queue to consume from
        :param authz_check: Callable that takes the message dict and returns
                            True if the user is authorized to consume it
        :param ack_tracker: Tracker for in-flight messages awaiting client acks
        :param on_cleanup_complete: Optional async callback invoked after
                                    cleanup finishes (e.g. to return a channel
                                    to the pool)
        :param on_denied: Optional callback given the event type of each
                          refused event once its skip-ack succeeds; see
                          ``_parse_and_authorize``
        """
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

                    delivery_tag = ack_tracker.track(message)
                    event_message.delivery_tag = delivery_tag
                    yield event_message

                except DEAD_CHANNEL_EXC as exc:
                    # One of the loop's own broker operations on a delivery
                    # it holds -- the shutdown nack, the refusal skip-ack,
                    # the unparseable-body skip-ack, or the
                    # authorization-failure nack -- found the channel dead.
                    # Those deliveries arrived on the consumer's own
                    # channel, so this is direct evidence the consumer's
                    # incarnation is gone: the broker requeued its
                    # deliveries and dropped the consumer. It is recorded
                    # as consumer loss so the cleanup narrows, and the
                    # stream ends with the same reconnect guidance as every
                    # other dead-channel path. No queue-existence check is
                    # made first; a deleted queue surfaces as NOT_FOUND on
                    # the reconnect. Client settles do not come through
                    # here: they run on the settle side of the servicer's
                    # merge and mark the tracker instead (see _cleanup).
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
            # The cleanup must be explicitly performed when consumption
            # is finished or interrupted: cancel the consumer, return
            # all in-flight and prefetched messages to RabbitMQ, then
            # return the channel. The in-flight deliveries, which the
            # client held unsettled, are requeued as failed so each spends
            # one unit of its delivery limit on every supported RabbitMQ
            # version, which bounds a client that keeps crashing on a
            # poison message. The prefetched ones, which the client never
            # received, are released with a nack, which on RabbitMQ 4.3 and
            # later spends nothing (see requeue_as_failed in ack_tracker).
            #
            # The consumer MUST be cancelled before the returns. If we
            # return first, RabbitMQ requeues the message to Ready
            # then immediately re-delivers it to our still-active
            # consumer, putting it right back to Unacked. The prefetch
            # drain seals the buffer before it nacks, so a delivery sent
            # just ahead of the CancelOk that reaches the callback after
            # the drain is nacked by the callback (see DeliveryBuffer).
            #
            # Running the cleanup in a separate asyncio.create_task
            # ensures it completes. There is a race condition where
            # requests end before the cleanup calls can be completed.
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
            # The loss is not always detected HERE. A client ack or nack
            # that fails against a dead channel discovers it first, on the
            # settle side of the servicer's merge. The tracker marks itself
            # at that failing settle, before the merge cancels this
            # generator's pending read, so the verdict reaches cleanup as
            # ``ack_tracker.channel_dead`` and narrows it identically. It
            # is read inside the task rather than when the task is
            # scheduled, so a mark from a settle that fails in between
            # still counts.
            async def _cleanup():
                try:
                    if consumer_tag is not None:
                        channel_dead = ack_tracker.channel_dead
                        if cls._should_cancel_consumer(consumer_lost_exc, channel_dead):
                            await cls._cancel_queue_consumer(consumer_tag, queue)
                        if cls._should_nack_outstanding(
                            consumer_lost_exc, channel_dead
                        ):
                            await ack_tracker.requeue_all_failed()
                            await cls._nack_prefetched_messages(messages_queue)
                finally:
                    if on_cleanup_complete:
                        await on_cleanup_complete()

            asyncio.create_task(_cleanup())
