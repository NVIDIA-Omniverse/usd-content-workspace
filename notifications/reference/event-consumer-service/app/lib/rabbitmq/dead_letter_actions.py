# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The REPLAY, DISCARD and LEAVE actions on a browsed dead letter.

``DeadLetterActions`` settles one dead letter a DLQ browse holds, by its
session delivery tag, and returns a structured result the servicer maps to an
operator-facing outcome; the result types are defined here too. It is a mixin
composed into ``DeadLetterConsumer`` in
``app/lib/rabbitmq/dead_letter_consumer.py``. Each action works on the browse
channel and tracker its caller passes in, so it needs nothing else from that
class.
"""

import enum
import logging
from dataclasses import dataclass

import aio_pika
import aiormq
import aiormq.abc
from notification_common.observability import safe_exceptions

from app.lib.rabbitmq.ack_tracker import AckTracker

# Lines moved out of dead_letter_consumer keep its logger name.
logger = logging.getLogger("app.lib.rabbitmq.dead_letter_consumer")


class ReplayStatus(enum.Enum):
    """
    Discriminator for the structured outcome of a single REPLAY action.

    The REPLAY handler returns the outcome rather than logging-and-swallowing
    so the servicer can surface an operator-facing ``ActionOutcome`` on the
    stream (SR-3.4). The servicer maps each status to its proto ``Outcome``:

    - :attr:`REPLAYED` -> ``Outcome.REPLAYED``
    - :attr:`ORIGIN_QUEUE_DELETED` -> ``Outcome.ORIGIN_QUEUE_DELETED``
    - :attr:`REPLAY_FAILED` -> ``Outcome.REPLAY_FAILED``
    - :attr:`REPLAY_REFUSED` -> ``Outcome.REPLAY_REFUSED`` (the dead letter's
      body could not be decoded into an event; nothing was settled and the
      session still holds the delivery)
    """

    REPLAYED = "replayed"
    ORIGIN_QUEUE_DELETED = "origin_queue_deleted"
    REPLAY_FAILED = "replay_failed"
    REPLAY_REFUSED = "replay_refused"


# The detail of a REPLAY_REFUSED result. Fixed text, so it never names the
# body or a parse exception.
REPLAY_REFUSED_DETAIL = (
    "replay refused: the message body is not an event, so it can never be "
    "delivered from its origin queue; discard it or leave it"
)

# The detail of a REPLAY_FAILED result whose publish returned neither a
# Basic.Ack nor the returned message: nothing confirmed the republish.
REPLAY_UNCONFIRMED_DETAIL = "republish to the origin queue was not confirmed"


@dataclass
class ReplayResult:
    """
    Structured, operator-facing outcome of a single REPLAY action.

    The handler's return value is the operator-facing signal: it lets the
    servicer distinguish REPLAYED vs ORIGIN_QUEUE_DELETED vs REPLAY_FAILED vs
    REPLAY_REFUSED so it can emit the right ``ActionOutcome`` report. No REPLAY
    failure path is silently logged-only — every path returns one of these.

    :param status: Which terminal state the REPLAY reached.
    :param origin_queue: The origin queue name (from ``x-death``) the republish
        targeted, or would have targeted on the
        :attr:`ReplayStatus.REPLAY_REFUSED` path. Carried on every result; it
        is the missing queue name on the
        :attr:`ReplayStatus.ORIGIN_QUEUE_DELETED` path.
    :param detail: A short human-readable note. ``None`` on the success and
        :attr:`ReplayStatus.ORIGIN_QUEUE_DELETED` paths; carries the failure
        description on the :attr:`ReplayStatus.REPLAY_FAILED` path and
        :data:`REPLAY_REFUSED_DETAIL` on the
        :attr:`ReplayStatus.REPLAY_REFUSED` path.
    """

    status: ReplayStatus
    origin_queue: str
    detail: str | None = None


class ActionStatus(enum.Enum):
    """
    Discriminator for the structured outcome of a single DISCARD or LEAVE.

    Parallels :class:`ReplayStatus` so the servicer can map every non-replay
    per-tag action to a proto ``Outcome`` uniformly (SR-3.4):

    - :attr:`DISCARDED` -> ``Outcome.DISCARDED`` (DISCARD acked the DLQ copy)
    - :attr:`LEFT` -> ``Outcome.LEFT`` (LEAVE nacked-requeued the DLQ copy)
    - :attr:`UNKNOWN_TAG` -> the servicer surfaces or skips an
      unknown/already-actioned delivery tag without crashing the stream
    """

    DISCARDED = "discarded"
    LEFT = "left"
    UNKNOWN_TAG = "unknown_tag"


@dataclass
class ActionResult:
    """
    Structured, operator-facing outcome of a single DISCARD or LEAVE action.

    Modeled on :class:`ReplayResult` so the servicer maps DISCARD ->
    ``Outcome.DISCARDED`` and LEAVE -> ``Outcome.LEFT`` the same way it maps a
    :class:`ReplayResult`. An unknown/already-actioned delivery tag yields an
    :attr:`ActionStatus.UNKNOWN_TAG` result (no exception escapes the handler),
    matching the ack-unknown-tag behavior of ``_listen_for_durable_acks``: it
    is logged and the result is returned so the servicer can surface or skip it
    without crashing the stream.

    :param status: Which terminal state the action reached.
    :param delivery_tag: The session delivery tag the action targeted.
    :param detail: A short human-readable note. ``None`` on the success paths;
        carries the description on the :attr:`ActionStatus.UNKNOWN_TAG` path.
    """

    status: ActionStatus
    delivery_tag: int
    detail: str | None = None


class DeadLetterActions:
    """
    The REPLAY, DISCARD and LEAVE actions of ``DeadLetterConsumer``, which is
    composed from it.

    Each action works on the browse channel and tracker its caller passes in.
    """

    @classmethod
    async def replay(
        cls,
        channel: aio_pika.abc.AbstractChannel,
        ack_tracker: AckTracker,
        delivery_tag: int,
        origin_queue: str,
    ) -> ReplayResult:
        """
        Republish a dead-letter to its origin queue, ack-on-confirm (REPLAY).

        Implements SR-3.3 (no-loss republish) and SR-3.4 (no-loss when the
        origin queue is gone). The DLQ copy is acked ONLY after the broker
        confirms the republish; on any failure the DLQ copy is left in place
        (nacked with ``requeue=True``) so the message is never lost, and a
        structured :class:`ReplayResult` is returned so the servicer can emit
        the matching operator-facing report.

        A dead letter tracked as not replayable (its body could not be decoded
        into an event, see ``AckTracker.is_replayable``) is refused before
        anything else: the result is :attr:`ReplayStatus.REPLAY_REFUSED` with
        :data:`REPLAY_REFUSED_DETAIL`, and nothing is read, published, acked,
        or nacked. It is the only REPLAY path that settles nothing. The
        session keeps holding the delivery under the same tag, so a later
        DISCARD or LEAVE acts on it, and if neither comes the end-of-stream
        cleanup returns it to the DLQ like any other held delivery. Holding it
        rather than requeueing it means a client that replays every entry does
        not get the same message redelivered and refused in a loop.

        Mechanics (verified against the installed aio-pika 9.6.2 and aiormq
        6.9.4):

        - The republish reuses the SAME browse ``channel``, which is already in
          publisher-confirm mode (``publisher_confirms=True``) and, as every
          pool channel is, opened with aio-pika's default
          ``on_return_raises=False``. Awaiting ``Exchange.publish`` therefore
          awaits the broker's settlement of the publish, and what it RETURNS
          decides the outcome:

          - a ``Basic.Ack`` (``aiormq.spec.Basic.Ack``) is the only
            publish-confirmed signal, and only it leads to the DLQ copy's ack
            (:attr:`ReplayStatus.REPLAYED`);
          - the returned message (an ``aiormq.abc.DeliveredMessage``) means
            the broker returned the publish as unroutable, which
            ``mandatory=True`` asks for: the origin queue is gone
            (:attr:`ReplayStatus.ORIGIN_QUEUE_DELETED`). On this channel a
            return does NOT raise; it is the ``Basic.Return`` that resolves
            the confirmation, and the ``Basic.Ack`` the broker sends after it
            is discarded. Treating a normal return as success would ack the
            DLQ copy of a message the broker had dropped. On a channel opened
            with ``on_return_raises=True`` the same return is raised as
            :class:`aio_pika.exceptions.PublishError` and handled the same
            way;
          - anything else returned, such as ``None`` from a channel without
            publisher confirms, confirms nothing
            (:attr:`ReplayStatus.REPLAY_FAILED`).

          A ``Basic.Nack`` raises a plain
          :class:`aio_pika.exceptions.DeliveryError`, and it and any other
          raised failure are :attr:`ReplayStatus.REPLAY_FAILED`. Every path
          but REPLAYED nacks the DLQ copy with ``requeue=True``.
        - We publish to the channel's ready-made ``default_exchange`` (the
          nameless ``""`` default exchange) with ``routing_key`` = the origin
          queue name. The default exchange auto-binds every queue to its own
          name, so this routes iff the origin queue still exists. An empty
          origin queue routes nowhere, because no queue is named ``""``.
        - The republished message carries the ORIGINAL body bytes and
          ``delivery_mode=PERSISTENT`` (moot: origin queues are quorum queues).

        Replay-target invariant
        ------------------------
        ``origin_queue`` MUST be the value decoded from the message's
        ``x-death`` entry — never a client-supplied value. That is what
        confines a replay to the one queue the message was dead-lettered
        from: the caller names a delivery tag, not a destination, so it
        cannot steer a replayed message into a queue of its choosing. The
        coarse ``inspect-and-replay-all-dlq`` permission grants
        visibility and action across every queue's dead letters by design,
        and stays deployment-wide even where per-queue durable-queue
        authorization is enforced; the eventual re-consume still runs the
        existing per-event ``authz_check`` unchanged.

        Note what that guarantee is and is not. It is "the replay caller
        cannot choose the destination"; it is NOT "a replay cannot cross
        clients". ``origin_queue`` is ``event-queue:<id>`` in a flat
        namespace, so if the original queue goes away — deleted explicitly,
        or reaped after the idle-expiry window — and another principal then
        creates a queue with the same id, a later replay delivers the original
        owner's dead-lettered messages into that principal's queue. Who can
        do that depends on the durable-queue authorization mode: by default
        any principal holding ``create-durable-queues``; with per-queue
        authorization on, only a principal granted create on that id (a
        deleted queue's grants remain and cover a re-created one). The name
        alone cannot close the gap, because a broker name that encoded the
        owner would be invalidated by any change to the owner's identity
        string.

        :param channel: The browse channel (already in publisher-confirm mode).
        :param ack_tracker: The session tracker holding the raw aio-pika message
            keyed by ``delivery_tag``.
        :param delivery_tag: The session delivery tag of the DLQ copy to replay.
        :param origin_queue: The origin queue name decoded from ``x-death``
            (NOT client input).
        :return: A :class:`ReplayResult` the servicer maps to an ``Outcome``.
        """
        # Refuse a dead letter whose body could not be decoded before touching
        # it: it is left tracked, unsettled, under the same tag.
        if not ack_tracker.is_replayable(delivery_tag):
            return ReplayResult(
                status=ReplayStatus.REPLAY_REFUSED,
                origin_queue=origin_queue,
                detail=REPLAY_REFUSED_DETAIL,
            )

        # Read (do not yet pop) the raw aio-pika message so we still hold it for
        # an ack-on-confirm or a nack-on-failure decision.
        message = ack_tracker.get(delivery_tag)

        republish = aio_pika.Message(
            message.body,
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        )

        try:
            # Awaiting under publisher confirms blocks until the broker settles
            # the publish. On this channel (on_return_raises=False) an
            # unroutable mandatory publish does NOT raise: it resolves with the
            # returned message, so the result must be checked below.
            confirmation = await channel.default_exchange.publish(
                republish,
                routing_key=origin_queue,
                mandatory=True,
            )
        except aio_pika.exceptions.PublishError:
            # The same unroutable return, raised instead because the channel
            # was opened with on_return_raises=True. Handled with the returned
            # message below.
            returned = True
        except Exception as exc:
            # Any other publish failure -- a broker Basic.Nack (raised as a
            # plain DeliveryError), a channel or connection error: LEAVE the
            # DLQ copy in place (no loss) and report REPLAY_FAILED. Never
            # silently log-and-swallow — the caller needs the signal. The
            # detail goes back to the client, so it names only the exception
            # class. The log line below keeps the traceback's frames, and
            # names the exception as describe_exception renders it, so the
            # text of an exception the service did not compose, which can
            # carry broker or connection internals, is not logged either.
            detail = f"republish to the origin queue failed ({type(exc).__name__})"
            safe_exceptions.log_exception(
                logger,
                logging.ERROR,
                "REPLAY publish to origin queue '%s' failed; leaving "
                "dead-letter in place",
                origin_queue,
                exc=exc,
            )
            await ack_tracker.nack(delivery_tag, requeue=True)
            return ReplayResult(
                status=ReplayStatus.REPLAY_FAILED,
                origin_queue=origin_queue,
                detail=detail,
            )
        else:
            returned = isinstance(confirmation, aiormq.abc.DeliveredMessage)

        if returned:
            # The broker returned the republish as unroutable: the origin
            # queue no longer exists (or nothing is bound to the routing key).
            # LEAVE the DLQ copy in place (no loss) and report the condition so
            # the servicer can surface ORIGIN_QUEUE_DELETED. An empty origin
            # queue (no x-death, e.g. a direct publish to the DLX) lands here
            # too: no queue is named "", so the publish is unroutable.
            logger.warning(
                "REPLAY origin queue '%s' is gone (unroutable); leaving "
                "dead-letter in place",
                origin_queue,
            )
            await ack_tracker.nack(delivery_tag, requeue=True)
            return ReplayResult(
                status=ReplayStatus.ORIGIN_QUEUE_DELETED,
                origin_queue=origin_queue,
            )

        if not isinstance(confirmation, aiormq.spec.Basic.Ack):
            # Only a Basic.Ack confirms the republish. Anything else (None,
            # from a channel without publisher confirms) proves nothing, so
            # the DLQ copy is LEFT in place (no loss) and REPLAY_FAILED
            # reported, exactly as for a raised failure.
            logger.error(
                "REPLAY publish to origin queue '%s' was not confirmed "
                "(got %s); leaving dead-letter in place",
                origin_queue,
                type(confirmation).__name__,
            )
            await ack_tracker.nack(delivery_tag, requeue=True)
            return ReplayResult(
                status=ReplayStatus.REPLAY_FAILED,
                origin_queue=origin_queue,
                detail=REPLAY_UNCONFIRMED_DETAIL,
            )

        # Publish confirmed by a Basic.Ack: only now is it safe to ack the DLQ
        # copy.
        await ack_tracker.ack(delivery_tag)
        return ReplayResult(
            status=ReplayStatus.REPLAYED,
            origin_queue=origin_queue,
        )

    @classmethod
    async def discard(
        cls,
        ack_tracker: AckTracker,
        delivery_tag: int,
    ) -> ActionResult:
        """
        Drop a dead-letter from the DLQ by acking its DLQ copy (DISCARD).

        Implements SR-3.3's DISCARD action: ack the tracked DLQ message so the
        broker removes it from the DLQ, and remove it from the in-flight
        registry. Returns a structured :class:`ActionResult` the servicer maps
        to ``Outcome.DISCARDED`` so DISCARD reports like REPLAY (SR-3.4).

        An unknown/already-actioned delivery tag is handled gracefully: the
        ``KeyError`` from the tracker is caught and logged (matching the
        ack-unknown-tag behavior of ``_listen_for_durable_acks``), and an
        :attr:`ActionStatus.UNKNOWN_TAG` result is returned so the servicer can
        surface or skip it without crashing the stream.

        :param ack_tracker: The session tracker holding the raw aio-pika message
            keyed by ``delivery_tag``.
        :param delivery_tag: The session delivery tag of the DLQ copy to drop.
        :return: An :class:`ActionResult` the servicer maps to an ``Outcome``.
        """
        try:
            await ack_tracker.ack(delivery_tag)
        except KeyError:
            logger.warning(
                "DISCARD for unknown delivery_tag=%s (already actioned?)",
                delivery_tag,
            )
            return ActionResult(
                status=ActionStatus.UNKNOWN_TAG,
                delivery_tag=delivery_tag,
                detail="unknown or already-actioned delivery tag",
            )
        return ActionResult(status=ActionStatus.DISCARDED, delivery_tag=delivery_tag)

    @classmethod
    async def leave(
        cls,
        ack_tracker: AckTracker,
        delivery_tag: int,
    ) -> ActionResult:
        """
        Return a dead-letter to the DLQ by nack-requeueing its copy (LEAVE).

        Implements SR-3.3's LEAVE action: nack the tracked DLQ message with
        ``requeue=True`` so the broker returns it to the DLQ (no loss), and
        remove it from the in-flight registry. Returns a structured
        :class:`ActionResult` the servicer maps to ``Outcome.LEFT`` so LEAVE
        reports like REPLAY (SR-3.4).

        An unknown/already-actioned delivery tag is handled gracefully: the
        ``KeyError`` from the tracker is caught and logged (matching the
        ack-unknown-tag behavior of ``_listen_for_durable_acks``), and an
        :attr:`ActionStatus.UNKNOWN_TAG` result is returned so the servicer can
        surface or skip it without crashing the stream.

        :param ack_tracker: The session tracker holding the raw aio-pika message
            keyed by ``delivery_tag``.
        :param delivery_tag: The session delivery tag of the DLQ copy to leave.
        :return: An :class:`ActionResult` the servicer maps to an ``Outcome``.
        """
        try:
            await ack_tracker.nack(delivery_tag, requeue=True)
        except KeyError:
            logger.warning(
                "LEAVE for unknown delivery_tag=%s (already actioned?)",
                delivery_tag,
            )
            return ActionResult(
                status=ActionStatus.UNKNOWN_TAG,
                delivery_tag=delivery_tag,
                detail="unknown or already-actioned delivery tag",
            )
        return ActionResult(status=ActionStatus.LEFT, delivery_tag=delivery_tag)
