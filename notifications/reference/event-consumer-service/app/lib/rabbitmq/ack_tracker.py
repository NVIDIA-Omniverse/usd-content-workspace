# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import functools
import logging
from typing import Awaitable, Callable

import aio_pika
from aio_pika.abc import AbstractIncomingMessage
from notification_common.observability import safe_exceptions

logger = logging.getLogger(__name__)

# The exceptions by which an AMQP operation reports that the channel it was
# issued on is dead. Catching one of these is proof that the channel
# incarnation the operation went to is gone, so the session's deliveries on
# it were requeued by the broker and its consumer no longer exists:
#
# * ChannelInvalidStateError -- the channel wrapper has no usable underlay.
# * ChannelClosed, with its per-reply-code subclasses such as
#   ChannelPreconditionFailed -- the broker closed the channel.
# * AMQPConnectionError, with ConnectionClosed and its subclasses -- the
#   connection carrying the channel closed while the operation was in
#   flight, which takes every channel on it down too. aiormq raises this
#   class at an in-flight operation only when the connection closes; its
#   other raisers are connect-time only. The builtin ConnectionError, its
#   base class, is deliberately NOT included: only aiormq's own family says
#   the AMQP connection closed.
#
# Kept as a named tuple so every `except` that uses it stays a name rather
# than an inline `except (A, B):`, which Black 25 strips the parens from on
# py3.14 (see b.8qg).
DEAD_CHANNEL_EXC = (
    aio_pika.exceptions.ChannelInvalidStateError,
    aio_pika.exceptions.ChannelClosed,
    aio_pika.exceptions.AMQPConnectionError,
)


async def requeue_as_failed(message: AbstractIncomingMessage) -> None:
    """
    Requeue a delivery as failed, spending one unit of its delivery limit.

    This is the return for a delivery a stream handed to its client that
    goes back unsettled: the client nacked it, or the stream ended while the
    client still held it. It is sent as ``basic.reject`` with requeue rather
    than ``basic.nack``, because RabbitMQ 4.3 tells the two apart on a quorum
    queue. From 4.3 the delivery limit is checked against the message's
    ``delivery_count``, which a reject raises (the broker applies it as a
    modify with ``delivery_failed``) and a nack does not: a nacked message is
    released, and its nacks never dead-letter it (the 4.3.0 release notes;
    ``return_one`` in ``rabbit_fifo``). On 4.0 to 4.2 the two methods are the
    same operation at the queue and both count. So a reject keeps the limit,
    and with it the dead-lettering of a poison message, on every supported
    version. On 4.3 the ``x-delivery-count`` header carries
    ``delivery_count``, so it rises with each reject. On a classic queue,
    which has no delivery limit, the two requeue alike.

    A return of a delivery the client never received, and every return of a
    dead letter to its DLQ, is a release instead and stays a nack (see
    :meth:`AckTracker.nack`).

    ``requeue=True`` is load-bearing: aio-pika's ``reject`` defaults to
    ``requeue=False``, which would dead-letter the message at once with the
    reason ``rejected``. A reject takes a single delivery tag, as every
    settle in this service does.

    :raises DEAD_CHANNEL_EXC: if the delivery's channel is dead, exactly as a
        nack would.
    """
    await message.reject(requeue=True)


async def _ack(message: AbstractIncomingMessage) -> None:
    """Ack a delivery. A named coroutine so tracebacks name the settle."""
    await message.ack()


async def _release(message: AbstractIncomingMessage, requeue: bool = True) -> None:
    """
    Release a delivery with ``basic.nack``.

    With requeue, that spends nothing of the delivery limit on RabbitMQ 4.3
    and later (see :func:`requeue_as_failed`). A named coroutine, like that
    one, so tracebacks name the settle.
    """
    await message.nack(requeue=requeue)


class AckTracker:
    """
    Tracks in-flight messages for client ack support.

    Each consume session gets its own AckTracker. Messages are tracked
    after being sent to the client, and removed when they are settled by
    one of three methods: :meth:`ack`; :meth:`requeue_failed`, which a
    client nack on a durable stream uses to return a delivery it failed to
    process; and :meth:`nack`, a release that the DLQ browse alone uses. When
    the stream ends, the unsettled messages are requeued by the matching
    drain: :meth:`requeue_all_failed` on a durable stream, and
    :meth:`nack_all` on the DLQ browse. :func:`requeue_as_failed` says why
    the two kinds of return use different AMQP methods.

    A tracker also carries the session's channel-dead verdict (see
    :meth:`mark_channel_dead`), which is the settle side's half of the
    signal that decides how the consume loop cleans up.

    On the DLQ browse path it also keeps two per-tag facts about each
    dead letter: the decoded origin queue (``_origin_queue``, read by
    :meth:`origin_queue`) and whether the message can be replayed
    (``_not_replayable``, read by :meth:`is_replayable`). Only
    :meth:`describe_dead_letter` records them, and only on a tag already
    tracked, so they exist only for an in-flight tag, and they are evicted
    in lockstep with the in-flight entry. The browse tracks first and
    describes after decoding, so a tag is briefly tracked with neither fact
    recorded; with no origin queue cached, a REPLAY of such a tag is skipped
    as unknown rather than replayed.
    """

    def __init__(self):
        self._in_flight: dict[int, AbstractIncomingMessage] = {}
        # Parallel to _in_flight, keyed by the same delivery tag: the decoded
        # x-death-derived origin queue for a dead-lettered message. Populated
        # only by describe_dead_letter() (the DLQ browse path), so REPLAY can
        # recover it without re-decoding the message body. Evicted in
        # lockstep with _in_flight on every settle and drain.
        self._origin_queue: dict[int, str] = {}
        # The delivery tags of tracked dead letters that cannot be replayed:
        # those whose body could not be decoded into an event. Populated only
        # when describe_dead_letter() is given replayable=False (the DLQ
        # browse path), so REPLAY can refuse them without re-decoding the
        # message body. Evicted at the same points as _origin_queue: on
        # every settle and drain.
        self._not_replayable: set[int] = set()
        # Whether the channel these delivery tags live on is known dead. Set
        # only by mark_channel_dead(); see it for why this is tracker state
        # rather than a local of whoever noticed.
        self._channel_dead = False

    @property
    def in_flight_count(self) -> int:
        return len(self._in_flight)

    @property
    def channel_dead(self) -> bool:
        """
        Whether the channel this session's delivery tags lived on is dead.

        Read by the consume loop's cleanup to narrow itself the same way a
        consumer-loss detection does (see
        ``RabbitMQBase._should_nack_outstanding``).
        """
        return self._channel_dead

    def mark_channel_dead(self) -> None:
        """
        Record that the channel carrying these delivery tags has died.

        A session learns its channel is gone in one of two places. Inside
        the consume generator, the loop's own idle liveness poll or a
        failing broker operation of its own (a skip-ack, a nack, an aged
        ack) records the loss as the loop's ``consumer_lost_exc``. Outside
        it, a client settle -- an ack, a nack, a DLQ action -- goes to the
        broker and fails, which happens FIRST whenever the client is
        settling at the moment of the kill (the flagship ack-timeout case).
        That discovery is made on the settle side of the stream's
        ``merge``, outside the consume generator, so it cannot reach the
        generator's cleanup as a raised exception. When the settle's error
        reaches ``merge``, the merge cancels the event side's pending read,
        if it has one, and whenever the generator is then torn down its
        ``finally`` schedules the cleanup with the loop's own
        ``consumer_lost_exc`` still None.
        Unmarked, that cleanup would believe the channel healthy: it would
        cancel a consumer the broker has already dropped and nack delivery
        tags the broker requeued when it closed the channel -- futile
        round trips that log failures on exactly the incident path.

        Marking the tracker is how that out-of-band verdict gets in-band:
        the tracker is the one object both the settle side and the consume
        loop hold. :meth:`ack`, :meth:`requeue_failed` and :meth:`nack` mark
        it themselves, at the failing broker call and before the error
        leaves the tracker, so the mark is in place before ``merge`` can
        tear the event side down. That is direct evidence about the consume
        channel, not a guess: a delivery settles on the channel it arrived
        on, and deliveries only arrive on the incarnation the consumer was
        started on.

        This method is the only writer of the flag, everything runs on one
        event loop, and the flag only ever goes from False to True, so no
        lock is needed. Idempotent -- a second mark changes nothing.
        """
        self._channel_dead = True

    def track(self, message: AbstractIncomingMessage) -> int:
        """
        Track a message for later acking. Returns the delivery tag.

        A dead letter's origin queue and replayability are recorded
        separately, by :meth:`describe_dead_letter`.
        """
        tag = message.delivery_tag
        self._in_flight[tag] = message
        return tag

    def describe_dead_letter(
        self,
        delivery_tag: int,
        origin_queue: str,
        replayable: bool,
    ) -> None:
        """
        Record a tracked dead letter's origin queue and replayability.

        The only writer of either fact. The browse calls it after decoding a
        message it has already tracked with :meth:`track`, so the message is
        tracked, and settled on every exit path, even if the decode raises.
        Both facts are evicted with the in-flight entry, by every settle and
        drain.

        :param origin_queue: The decoded x-death-derived origin queue, ``""``
            when the message has none. Cached keyed by delivery tag so a
            later REPLAY can recover it via :meth:`origin_queue` without a
            second full decode of the message body. This MUST be the decoded
            origin queue (never client input) to preserve the replay-target
            invariant in ``DeadLetterConsumer.replay``.
        :param replayable: Whether a REPLAY may republish the message.
            ``False`` for a dead letter whose body could not be decoded into
            an event; the mark is read by :meth:`is_replayable` without a
            second decode of the body.
        :raises KeyError: if the delivery tag is not tracked. Nothing is
            recorded, so no fact can outlive its in-flight entry.
        """
        if delivery_tag not in self._in_flight:
            raise KeyError(delivery_tag)
        self._origin_queue[delivery_tag] = origin_queue
        if not replayable:
            self._not_replayable.add(delivery_tag)

    def origin_queue(self, delivery_tag: int) -> str | None:
        """
        Return the cached origin queue for a tracked dead-lettered message.

        Returns ``None`` for an unknown / already-actioned delivery tag (or a
        message tracked but not described by :meth:`describe_dead_letter`) so
        the caller can skip without crashing the stream.
        """
        return self._origin_queue.get(delivery_tag)

    def is_replayable(self, delivery_tag: int) -> bool:
        """
        Return whether a tracked dead letter may be replayed.

        ``False`` only for a tag described with ``replayable=False`` and not
        yet settled. Every other tag, including an unknown or
        already-actioned one, returns ``True``: this answers only the
        replayability question, and an unknown tag is the caller's to detect,
        as it already is through :meth:`origin_queue` or :meth:`get`. That
        includes a tag tracked but not yet described: it has no cached origin
        queue, so the REPLAY dispatcher skips it as unknown and never reaches
        this check.
        """
        return delivery_tag not in self._not_replayable

    def get(self, delivery_tag: int) -> AbstractIncomingMessage:
        """
        Return a tracked message by its delivery tag without removing it.

        Used by REPLAY to read the raw message body for republish before
        deciding (based on the publish-confirm outcome) whether to ack or
        nack-requeue the DLQ copy.

        :raises KeyError: if the delivery tag is not tracked
        """
        return self._in_flight[delivery_tag]

    async def ack(self, delivery_tag: int) -> None:
        """
        Ack a tracked message by its delivery tag.

        The tag is popped before the broker call, so it leaves the tracker
        whether or not the ack succeeds, and an unknown tag raises before
        anything reaches the broker.

        :raises KeyError: if the delivery tag is not tracked. The tracker
            is not marked.
        :raises DEAD_CHANNEL_EXC: if the delivery's channel is dead. The
            tracker is marked (see :meth:`mark_channel_dead`) before the
            same exception object is re-raised.
        """
        await self._settle(delivery_tag, _ack)

    async def requeue_failed(self, delivery_tag: int) -> None:
        """
        Requeue a tracked delivery its client failed to process.

        The caller is a client nack on the durable consume-with-acks stream.
        The delivery goes back to its queue for redelivery as failed, so it
        spends one unit of the queue's delivery limit on every supported
        RabbitMQ version (see :func:`requeue_as_failed`).

        The tag is popped before the broker call, so a nacked delivery cannot
        be returned a second time by :meth:`requeue_all_failed` during stream
        cleanup, and an unknown tag raises before anything reaches the
        broker.

        :raises KeyError: if the delivery tag is not tracked. The tracker
            is not marked.
        :raises DEAD_CHANNEL_EXC: if the delivery's channel is dead. The
            tracker is marked (see :meth:`mark_channel_dead`) before the
            same exception object is re-raised.
        """
        await self._settle(delivery_tag, requeue_as_failed)

    async def nack(self, delivery_tag: int, requeue: bool = True) -> None:
        """
        Release a single tracked dead letter back to the DLQ with a nack.

        The callers are the DLQ browse's actions, all with ``requeue=True``.
        REPLAY's two failure paths, an origin queue that is gone and a
        republish that cannot be confirmed, nack the DLQ copy so it stays in
        the DLQ (no loss). A LEAVE action nacks the DLQ copy to return it to
        the DLQ for later triage. A nack is a release, not a failed delivery:
        on RabbitMQ 4.3 and later it does not spend the DLQ's delivery limit,
        so a dead letter survives any number of LEAVEs even without the DLQ
        policy, provided it arrived below the DLQ's limit (see
        :func:`requeue_as_failed`). On 4.3 a dead letter's delivery count
        starts from the count it reached in its origin queue, so one that did
        not arrive below the limit, such as one from an origin queue on the
        default limit of 20, can be deleted on its first return, nack or not.
        A client nack on a durable stream uses :meth:`requeue_failed` instead.

        The tag is popped before the message is nacked, so a nacked delivery
        cannot be nacked a second time by :meth:`nack_all` during stream
        cleanup, and an unknown tag raises before anything reaches the
        broker.

        :raises KeyError: if the delivery tag is not tracked. The tracker
            is not marked.
        :raises DEAD_CHANNEL_EXC: if the delivery's channel is dead. The
            tracker is marked (see :meth:`mark_channel_dead`) before the
            same exception object is re-raised.
        """
        await self._settle(delivery_tag, functools.partial(_release, requeue=requeue))

    async def _settle(
        self,
        delivery_tag: int,
        settle: Callable[[AbstractIncomingMessage], Awaitable[None]],
    ) -> None:
        """
        Pop a tracked delivery, evict its per-tag facts, then settle it.

        The shared body of :meth:`ack`, :meth:`requeue_failed` and
        :meth:`nack`, so the three keep one contract: an unknown tag raises
        ``KeyError`` before the broker call and without marking the tracker,
        and a dead-channel error marks the tracker before it is re-raised.
        """
        message = self._in_flight.pop(delivery_tag)
        self._origin_queue.pop(delivery_tag, None)
        self._not_replayable.discard(delivery_tag)
        try:
            await settle(message)
        except DEAD_CHANNEL_EXC:
            self.mark_channel_dead()
            raise

    async def requeue_all_failed(self) -> None:
        """
        Requeue every in-flight delivery as failed when a durable stream ends.

        Called by the durable consume-with-acks stream's cleanup, whatever
        ended the stream: a client disconnect, a stream error, a server
        shutdown or a consumer cancel on a live channel. The client held
        these deliveries unsettled, so each spends one unit of its queue's
        delivery limit on every supported RabbitMQ version (see
        :func:`requeue_as_failed`). That keeps a client that crashes on a
        poison message bounded, as a lost consumer is in the broker itself.
        The drain is the one :meth:`nack_all` uses; see it for how the drain
        stays safe under concurrent settles and on a dead channel.
        """
        await self._drain(requeue_as_failed)

    async def nack_all(self) -> None:
        """
        Release every in-flight dead letter back to the DLQ with a nack.

        Called when a DLQ browse ends. A dead letter left in place is not a
        failed delivery, so it is released rather than requeued as failed
        (see :meth:`nack`); a durable stream's cleanup uses
        :meth:`requeue_all_failed` instead.

        Drains by popping rather than iterating ``_in_flight`` in place.
        Each settle awaits, and cleanup runs in a detached task, so a client
        settle can land on the tracker during any of those awaits --
        iterating the live dict would raise ``RuntimeError: dictionary
        changed size during iteration`` and abandon every message not yet
        reached, unsettled. Popping each entry BEFORE its await also settles
        it exactly once: a concurrent client settle for the same tag now
        takes the tracker's unknown-tag KeyError path instead of
        double-settling a delivery.

        On a channel known dead there is nothing to return: the broker
        requeued every unacked delivery when it closed the channel, and the
        tags themselves died with that incarnation. The messages are
        dropped instead. Cleanup already skips the drain on that path (see
        ``RabbitMQBase._should_nack_outstanding``); the check here is what
        makes the tracker safe for any other caller to drain.

        A failed settle is logged and the drain moves on. Both drains log
        the same text, which names a nack whichever method was sent.
        """
        await self._drain(_release)

    async def _drain(
        self, settle: Callable[[AbstractIncomingMessage], Awaitable[None]]
    ) -> None:
        """
        Settle every in-flight delivery with ``settle``; see :meth:`nack_all`.
        """
        if self._channel_dead:
            logger.debug(
                "Abandoning %s in-flight message(s) on a dead channel; the "
                "broker requeued them when it closed the channel",
                len(self._in_flight),
            )
            self._in_flight.clear()
            self._origin_queue.clear()
            self._not_replayable.clear()
            return

        while self._in_flight:
            tag, message = self._in_flight.popitem()
            self._origin_queue.pop(tag, None)
            self._not_replayable.discard(tag)
            try:
                await settle(message)
            except Exception as exc:
                safe_exceptions.log_exception(
                    logger,
                    logging.ERROR,
                    "Failed to nack in-flight message with delivery_tag=%s",
                    tag,
                    exc=exc,
                )
        self._origin_queue.clear()
        self._not_replayable.clear()
