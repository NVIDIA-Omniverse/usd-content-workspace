# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Manual-ack browse consumer over the single global dead-letter queue (DLQ).

SR-3.5 fixes the browse primitive as a manual-ack consumer on the quorum DLQ
with a bounded prefetch (a small page), NOT ``basic_get``: a consumer gives
stable per-message session delivery tags for REPLAY / DISCARD / LEAVE,
preserves requeue-on-LEAVE, and composes with the ``merge`` pattern
(``app.lib.streams``). Concurrent operators and multiple replicas are competing
consumers on the single global DLQ (each message delivered to one session at a
time); the prefetch bound caps how many DLQ messages one session holds
in-flight.

Epic 1 already declared the DLQ (durable quorum, self-bounded, bound to the
DLX) in ``EventConsumerConnector._declare_dead_letter_topology``. This consumer
**browses** that existing queue with ``passive=True`` and MUST NOT re-declare
it or its arguments.

Unlike the durable consume path, the DLQ browse path does NOT run a per-event
``authz_check`` while browsing — the coarse permission gates the whole RPC.
Per-event ``authz_check`` still applies on the eventual re-consume after a
REPLAY, unchanged and elsewhere.
"""

import asyncio
import logging
from typing import AsyncGenerator

import aio_pika
from notification_common.errors.errors import QueueNotFoundError

from app.config import settings
from app.lib.rabbitmq.ack_tracker import DEAD_CHANNEL_EXC, AckTracker
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from app.lib.rabbitmq.consumer_start import DeliveryBuffer
from app.lib.rabbitmq.dead_letter import (
    DecodedDeadLetter,
    decode_dead_lettered_message,
)
from app.lib.rabbitmq.dead_letter_actions import DeadLetterActions
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase

logger = logging.getLogger(__name__)


class DeadLetterConsumer(DeadLetterActions, RabbitMQBase):
    """
    Manual-ack browse consumer over the single global DLQ.

    Kept separate from ``DurableQueueConsumer`` so DLQ-specific semantics
    (browse a passively-declared global queue by name, no per-event authz,
    requeue-on-disconnect) stay distinct from the durable-queue consume path,
    while still reusing ``RabbitMQBase``'s channel / consume / cleanup helpers.
    It is composed with ``DeadLetterActions``
    (``app/lib/rabbitmq/dead_letter_actions.py``: the REPLAY, DISCARD and LEAVE
    actions and their result types) over ``RabbitMQBase``.
    """

    @classmethod
    async def browse(
        cls,
    ) -> tuple[
        AsyncGenerator[DecodedDeadLetter, None],
        AckTracker,
        aio_pika.abc.AbstractChannel,
    ]:
        """
        Browse the DLQ as a manual-ack consumer with a bounded prefetch.

        Returns a tuple of (decoded dead-letter generator, ack tracker, browse
        channel). Each yielded :class:`DecodedDeadLetter` carries its
        session-scoped ``delivery_tag`` (the handle the servicer uses for
        REPLAY / DISCARD / LEAVE via the tracker). A dead letter whose body
        could not be decoded is yielded as a placeholder record (its
        ``undecodable_problem`` is set) rather than ending the browse. Messages
        are NOT acked while browsing; on stream exit, anything still in-flight
        is nacked with ``requeue=True`` so un-actioned dead-letters return to
        the DLQ (LEAVE semantics).

        The browse ``channel`` is surfaced to the caller so REPLAY can
        republish on the SAME publisher-confirm channel (see :meth:`replay`)
        without opening a second one. The generator retains sole ownership of
        the channel's lifecycle: it returns the channel to the pool on cleanup
        (via ``on_cleanup_complete``). The caller MUST NOT close or return the
        channel itself; it only uses it to drive :meth:`replay` while the
        generator is live.

        :return: (async generator of DecodedDeadLetter, AckTracker instance,
            the publisher-confirm browse channel for REPLAY)
        """
        ack_tracker = AckTracker()
        channel = await cls.connector.get_channel_direct(durable_pool=True)

        # The set_qos / get-queue calls between checkout and the consumer's
        # own try/finally are unprotected and can fail (broker error, queue
        # not found, gRPC stream cancelled). Without this guard the pool
        # checkout leaks with client_count=1 forever.
        try:
            await channel.set_qos(
                prefetch_count=settings.settings.dead_letter_browse_prefetch_count
            )
            queue = await cls._get_dead_letter_queue(channel)
        except BaseException:
            await cls.connector.return_channel(channel)
            raise

        logger.debug("Browsing dead-letter queue '%s' with client acks", queue.name)

        async def _generator() -> AsyncGenerator[DecodedDeadLetter, None]:
            async def _return_channel():
                await cls.connector.return_channel(channel)

            consumer = cls._browse_with_client_acks(
                queue,
                ack_tracker,
                on_cleanup_complete=_return_channel,
            )
            try:
                async for record in consumer:
                    yield record
            finally:
                await consumer.aclose()

        return _generator(), ack_tracker, channel

    @classmethod
    async def _get_dead_letter_queue(cls, channel) -> aio_pika.abc.AbstractQueue:
        """
        Get the existing global DLQ by configured name, passively.

        Unlike ``RabbitMQBase.get_queue``, the DLQ has a fixed global name
        (not a per-queue-id name), so this declares it directly
        by ``settings.dead_letter_queue_name``. ``passive=True`` asserts the
        queue exists without re-declaring it or its arguments; ``robust=False``
        keeps aio-pika's RobustChannel from storing the passive reference in
        its internal ``_queues`` (matching ``get_queue``'s robustness handling
        and avoiding an infinite reconnect loop after a broker restart).
        """
        queue_name = settings.settings.dead_letter_queue_name
        try:
            return await channel.declare_queue(  # type: ignore
                queue_name,
                passive=True,
                robust=False,
            )
        except aio_pika.exceptions.ChannelClosed:
            raise QueueNotFoundError(queue_name=queue_name)

    @staticmethod
    def held_dead_letter(
        ack_tracker: AckTracker, delivery_tag: int
    ) -> DecodedDeadLetter | None:
        """
        Decode the dead letter a browse session holds under a delivery tag.

        The access records' dead-letter action records read the dead letter's
        origin queue, event type and resource id from here, before the action
        settles it: a settle evicts the tag from the tracker. The held message
        is decoded again rather than kept decoded, so the tracker holds no
        extra per-tag state for it; dead-letter actions are rare and operator
        driven.

        :param ack_tracker: The session's tracker.
        :param delivery_tag: The session delivery tag an action names.
        :return: The decoded dead letter, or ``None`` for a tag the session
            does not hold, or when anything else goes wrong. Never raises.
        """
        try:
            return decode_dead_lettered_message(ack_tracker.get(delivery_tag))
        except Exception:
            return None

    @classmethod
    def _decode_and_track(
        cls,
        message: aio_pika.abc.AbstractIncomingMessage,
        ack_tracker: AckTracker,
    ) -> DecodedDeadLetter:
        """
        Track one dequeued dead letter under its delivery tag, then decode it.

        The raw message is tracked FIRST, before anything that could raise,
        so every dead letter the browse reads is tracked by construction and
        then settled by DISCARD, LEAVE, REPLAY, or the end-of-stream nack.
        That holds whatever the decode does: it does not raise for a body (a
        body it cannot decode becomes a placeholder record), and if it ever
        raised anything else, the exception would end the browse with the
        delivery already tracked, so the cleanup's nack returns it to the DLQ.

        Only after the decode are the dead letter's facts recorded on the
        tracker: its origin queue, which is always a string (``""`` when the
        message has no ``x-death``) and never ``None``, so a REPLAY of the tag
        reaches ``replay`` rather than being skipped as an unknown tag; and,
        for a placeholder, that it cannot be replayed, so its REPLAY is
        refused. Until then the tag has no cached origin queue, so a REPLAY
        naming it is skipped as unknown and nothing can be republished, let
        alone to the wrong queue. No await separates the track from the
        record, so in practice no action can observe that window; a decode
        that raised would leave the tag in it until the cleanup's nack.

        Kept as one method so the browse loop and any test double of it share
        the same track-then-decode step.

        :param message: The raw aio-pika delivery from the DLQ consumer.
        :param ack_tracker: The session's tracker.
        :return: The decoded record, with its session ``delivery_tag`` set.
        """
        delivery_tag = ack_tracker.track(message)
        record = decode_dead_lettered_message(message)
        ack_tracker.describe_dead_letter(
            delivery_tag,
            record.origin_queue,
            replayable=record.undecodable_problem is None,
        )
        record.delivery_tag = delivery_tag
        return record

    @classmethod
    async def _browse_with_client_acks(
        cls,
        queue: aio_pika.abc.AbstractQueue,
        ack_tracker: AckTracker,
        on_cleanup_complete=None,
    ) -> AsyncGenerator[DecodedDeadLetter, None]:
        """
        Consume from the DLQ without auto-acking, decoding each message.

        Mirrors ``RabbitMQBase._consume_with_client_acks`` but for the DLQ
        browse path: no per-event authz, and each message is decoded into a
        :class:`DecodedDeadLetter` carrying its session delivery tag (see
        :meth:`_decode_and_track`). A message whose body cannot be decoded
        into an event is not dropped, and does not end the browse: it is
        yielded as a placeholder record and tracked as not replayable. The raw
        aio-pika message stays held by the ``AckTracker`` so the servicer can
        ack (DISCARD), nack-requeue (LEAVE), or republish-then-ack (REPLAY) it
        later by delivery tag. On disconnect or shutdown, all in-flight
        messages are nacked back to the DLQ for redelivery, unless the
        channel is already known dead, in which case the broker has
        requeued them itself and the nacks are skipped.

        :param queue: The DLQ to browse from.
        :param ack_tracker: Tracker for in-flight messages awaiting client
                            action.
        :param on_cleanup_complete: Optional async callback invoked after
                                    cleanup finishes (e.g. to return a channel
                                    to the pool).
        """
        # Initialize before the try block so the finally can run even if
        # _start_consuming_from_queue raises. on_cleanup_complete MUST run on
        # every exit path so the caller's pool-channel release fires;
        # otherwise the pool checkout leaks.
        #
        # consumer_tag is still None at the cleanup's guard when the start
        # failed or was cancelled. A consumer that a cancelled start registers
        # late belongs to the reclaim that _start_consuming_from_queue hands it
        # to, so None there means there is nothing for this loop to cancel or
        # nack.
        messages_queue: DeliveryBuffer | None = None
        consumer_tag: str | None = None
        # Set when the browse ends because the AMQP consumer itself died:
        # either the idle liveness poll classified the loss, or the loop's
        # own shutdown nack failed with a dead-channel error. Written only by
        # the loop, in its two `except` handlers below, before its `finally`
        # schedules the cleanup. The exception is kept rather than a bare
        # flag because it carries the channel state observed at DETECTION
        # time, which is what decides the cleanup path (see _cleanup).
        consumer_lost_exc: Exception | None = None

        try:
            messages_queue, consumer_tag = await cls._start_consuming_from_queue(queue)
            # Pin the channel incarnation the consumer is attached to, with no
            # await in between, so the liveness poll can tell a channel that
            # died and reopened from one that never died.
            started_incarnation = cls._channel_incarnation(queue)
            while True:
                if cls.connector.closing:
                    return

                try:
                    message = await cls._next_message(
                        messages_queue, queue, consumer_tag, started_incarnation
                    )
                except cls._CONSUMER_LOST_EXC as exc:
                    # A shutdown that lands mid-classification is a clean end,
                    # not a consumer-loss error -- surfacing one would turn an
                    # ordinary pod shutdown into a spurious INTERNAL for the
                    # client. Mirrors the `except Exception` handler below;
                    # the dead-channel handler there records its verdict even
                    # on a shutdown, for the reason given at it.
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

                    record = cls._decode_and_track(message, ack_tracker)
                    yield record

                except DEAD_CHANNEL_EXC as exc:
                    # The loop's own broker operation on a delivery it holds
                    # found the channel dead. Its only such operation is the
                    # shutdown nack, so today this records the verdict and
                    # returns; the raise is kept so the browse follows the
                    # same rule as the consume loops in RabbitMQBase. That
                    # delivery arrived on the consumer's own channel, so this
                    # is direct evidence the consumer's incarnation is gone,
                    # and it is recorded as consumer loss so the cleanup
                    # narrows. Client DLQ actions do not come through here:
                    # they run on the settle side of the servicer's merge and
                    # mark the tracker instead (see _cleanup).
                    #
                    # The verdict is recorded BEFORE the shutdown check, the
                    # opposite of the liveness handler above. That handler's
                    # classification can be produced by the shutdown itself,
                    # so on a shutdown it is not evidence of anything. A
                    # dead-channel error proves the channel is gone whatever
                    # the reason the browse is ending, so the futile cancel
                    # and nacks are skipped either way; only the client-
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
            # The cleanup must be explicitly performed when browsing is
            # finished or interrupted: cancel the consumer, nack all in-flight
            # and prefetched messages back to the DLQ, then return the channel.
            #
            # The consumer MUST be cancelled before nacking. If we nack first,
            # RabbitMQ requeues the message to Ready then immediately
            # re-delivers it to our still-active consumer, putting it right
            # back to Unacked. The prefetch drain seals the buffer before it
            # nacks, so a delivery sent just ahead of the CancelOk that reaches
            # the callback after the drain is nacked by the callback (see
            # DeliveryBuffer).
            #
            # Running the cleanup in a separate asyncio.create_task ensures it
            # completes. There is a race condition where requests end before
            # the cleanup calls can be completed.
            #
            # When the consumer itself was lost -- the liveness poll
            # classified the loss, or the loop's own shutdown nack found the
            # channel dead -- the cleanup narrows to the steps that can still
            # do something. The cancel is always futile
            # -- the broker has already dropped our tag from its registry --
            # so it is skipped on every consumer-lost path. The nacks are
            # skipped only where the broker has already disposed of the
            # deliveries itself: on a channel close (it requeues them) or a
            # deleted queue (they died with it). A per-consumer cancel on the
            # SAME channel incarnation requeues nothing, so those nacks DO run.
            # on_cleanup_complete still runs, so the channel is released on
            # every path.
            #
            # The loss is not always detected HERE. A DLQ action whose
            # settle fails against a dead channel discovers it first, on
            # the settle side of the servicer's merge. This session's
            # tracker marks itself at that failing settle, before the merge
            # cancels this generator's pending read, so the verdict reaches
            # cleanup as ``ack_tracker.channel_dead`` and narrows it
            # identically. It is read inside the task rather than when the
            # task is scheduled, so a mark from a settle that fails in
            # between still counts.
            async def _cleanup():
                try:
                    if consumer_tag is not None:
                        channel_dead = ack_tracker.channel_dead
                        if cls._should_cancel_consumer(consumer_lost_exc, channel_dead):
                            await cls._cancel_queue_consumer(consumer_tag, queue)
                        if cls._should_nack_outstanding(
                            consumer_lost_exc, channel_dead
                        ):
                            await ack_tracker.nack_all()
                            await cls._nack_prefetched_messages(messages_queue)
                finally:
                    if on_cleanup_complete:
                        await on_cleanup_complete()

            asyncio.create_task(_cleanup())
