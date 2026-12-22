# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The consumer-liveness check of ``RabbitMQBase``'s consume loops.

``ConsumerLiveness`` holds the idle wait for the next delivery, which polls
whether the stream's AMQP consumer is still attached, and the check that ends
the stream with ``ConsumerCancelledError`` or ``QueueNotFoundError`` once it is
not. ``ConsumerCancelledError`` is defined here too. The class is a mixin
composed into ``RabbitMQBase`` in ``app/lib/rabbitmq/rabbitmq_base.py``, and it
reaches ``connector`` and its sibling helpers, such as ``_assert_queue_exists``,
through ``cls``.
"""

import asyncio
import logging
import random

import aio_pika
from aio_pika.abc import AbstractQueue
from notification_common.errors.errors import (
    ClientFacingServerError,
    NotificationBaseException,
    QueueNotFoundError,
)
from notification_common.observability import safe_exceptions

from app.config import settings
from app.lib.queue_names import redact_queue_name

# Lines moved out of rabbitmq_base keep its logger name, the name operators and
# the runbook filter the liveness warnings on.
logger = logging.getLogger("app.lib.rabbitmq.rabbitmq_base")


class ConsumerCancelledError(ClientFacingServerError):
    """
    Raised when the broker cancelled our consumer, or killed the channel
    (or the connection) it lived on.

    Raising it does not prove the queue still exists. The
    consumer-liveness check confirms the queue still exists when it can
    reach the broker, and a deleted queue surfaces there as
    ``QueueNotFoundError`` instead. When the connection is down, or the
    check cannot reach the broker, it raises this error without checking.
    The consume loops (when one of their own broker operations finds the
    channel dead) and the servicer (when a client-driven operation does)
    also raise it without checking: a dead-channel error leaves no doubt
    about the channel, and a round trip to check the queue would cost
    every stream a temporary channel during a kill wave. If the queue was
    in fact deleted, the client learns it as ``NOT_FOUND`` on the
    reconnect this error asks for.

    The client's stream cannot recover in place: the AMQP consumer is
    gone, and its outstanding delivery tags died with the channel. The
    stream is therefore ended with this terminal error so the client
    reconnects rather than waiting on a queue nothing is consuming.

    It deliberately inherits the 500 status of its base rather than 503:
    503 is the capacity-shed code that the Envoy retry policy and the
    capacity metrics key on, and this is not a capacity condition.

    ``channel_closed`` records, AT DETECTION TIME, whether the channel
    incarnation the consumer was started on had died. That fact decides
    how the consume loops clean up, and it is deliberately NOT the
    wrapper's ``is_closed`` at cleanup time: the channel is a
    RobustChannel, so it may have silently reopened, and the fresh
    incarnation's ``is_closed`` describes a channel that never carried
    our delivery tags. Carrying the fact on the exception is what keeps
    the cleanup decision pinned to the moment the loss was observed.
    """

    def __init__(self, queue_name: str, channel_closed: bool):
        # The broker queue name (`event-queue:<queue_id>`) is an internal
        # identifier, so it goes to the log-only `internal_message` and
        # the client gets generic guidance -- the same split
        # QueueNotFoundError uses. NotificationBaseException is called
        # directly because ClientFacingServerError.__init__ accepts no
        # `internal_message`; the "Internal Server Error: " prefix is
        # restated here because that is exactly what it would have added.
        #
        # "Log-only" is precisely why the name is redacted first: a
        # non-durable name embeds the stream's reconnect token, and this
        # message is logged on every stream the broker cancels.
        NotificationBaseException.__init__(
            self,
            "Internal Server Error: The broker cancelled this stream's "
            "consumer. Reconnect to resume consuming.",
            internal_message=f"queue_name: {redact_queue_name(queue_name)}",
        )
        self.channel_closed = channel_closed


class ConsumerLiveness:
    """
    The consumer-liveness side of ``RabbitMQBase``, which is composed from it.

    It reaches that class's ``connector`` and ``_assert_queue_exists`` through
    ``cls``.
    """

    # The two terminal outcomes of the consumer-liveness check, kept as a
    # named tuple attribute so every `except` in the consume loops stays a
    # name rather than an inline `except (A, B):` that Black 25 strips the
    # parens from on py3.14 (see b.8qg).
    _CONSUMER_LOST_EXC = (ConsumerCancelledError, QueueNotFoundError)

    # Fraction by which each idle liveness poll's deadline is stretched,
    # so the streams sharing a connection do not all wake at once. The
    # band is upward-only -- see _liveness_poll_timeout.
    _LIVENESS_POLL_JITTER = 0.15

    @classmethod
    async def _next_message(
        cls,
        messages_queue: asyncio.Queue,
        queue: AbstractQueue,
        consumer_tag: str,
        started_incarnation: object | None = None,
    ) -> aio_pika.abc.AbstractIncomingMessage | None:
        """
        Await the next delivery, checking consumer liveness while idle.

        aio-pika surfaces no notification when the broker cancels our
        consumer or kills the channel it lives on: aiormq handles the
        broker's Basic.Cancel by silently dropping the consumer from its
        registry, and a per-consumer cancel leaves the channel open so
        the channel close callbacks never fire either. A plain
        ``messages_queue.get()`` therefore blocks forever on a dead
        consumer, leaving the client's stream open and apparently
        healthy against a queue nothing is attached to. Polling the
        liveness predicate off the idle path turns that silent zombie
        into a prompt terminal error, at the cost of at most one check
        per ``consumer_liveness_poll_seconds`` of quiet.

        Cancelling ``asyncio.Queue.get()`` is item-safe: the cancelled
        getter is removed from the waiter list and the next waiter is
        re-woken, so a delivery that races the timeout stays queued and
        is returned by the next iteration.

        :param started_incarnation: The channel incarnation the consumer
            was started on (``_channel_incarnation``), passed through to
            the liveness check so a channel that died and was reopened
            underneath the poll is recognised as a death rather than as
            a live-channel cancel.
        :return: The next delivery, or ``None`` when the connector went
            into shutdown while this wait was idle. ``None`` means
            "clean shutdown, end the stream" -- an idle stream has no
            delivery to wait for and no error to report, and returning
            it here is what lets it honour ``start_servers``' contract
            that marking the connector closing makes the consume loops
            return. Without it an idle stream would keep polling until
            gRPC cancelled it.
        """
        while True:
            # Fast path for a stream that is actually flowing: a buffered
            # delivery needs none of the timer machinery `wait_for` sets
            # up and tears down per call. The liveness poll is a cost
            # paid only while genuinely idle.
            if not messages_queue.empty():
                return messages_queue.get_nowait()

            try:
                return await asyncio.wait_for(
                    messages_queue.get(),
                    timeout=cls._liveness_poll_timeout(),
                )
            except asyncio.TimeoutError:
                # Shutdown is not consumer loss: hand the loop the
                # clean-shutdown sentinel instead of classifying, so an
                # idle stream ends here rather than re-entering the wait
                # and polling until gRPC cancels it.
                if cls.connector.closing:
                    return None
                await cls._raise_if_consumer_lost(
                    queue, consumer_tag, started_incarnation
                )

    @classmethod
    def _liveness_poll_timeout(cls) -> float:
        """
        The idle-poll deadline for one ``_next_message`` wait, jittered.

        Every stream on the pod shares one AMQP connection, so a
        connection-level event leaves them all idle from the same
        instant. On an unjittered deadline their liveness checks would
        then land together, and the paths that do classify against the
        broker would arrive as one synchronized burst. Spreading each
        deadline over a ``_LIVENESS_POLL_JITTER``-wide band costs nothing
        and turns that burst back into a trickle.

        The band is UPWARD-ONLY -- ``[poll, poll * 1.15)`` -- because two
        properties have to hold at once and a symmetric band cannot hold
        both at the setting's own 1.0-second floor. The spread is the
        anti-stampede property; the floor is the anti-spin property, the
        setting's refusal to poll sub-second for broker-timescale events.
        A symmetric band needs a ``max(1.0, ...)`` clamp to keep the
        floor, and at ``poll=1.0`` that clamp swallows the whole downward
        half: measured, the deadlines collapse to a 0.007 s spread at
        poll=1.0 against 0.55 s at poll=2.0, i.e. the jitter goes inert
        at exactly the setting the tightest deployments would choose.
        Stretching upward instead keeps the full 15% spread at every
        value including the floor, and makes the clamp unnecessary --
        the result is never below ``poll``, which the setting already
        bounds at 1.0. The cost is a mean deadline 7.5% above the
        configured window, which is detection latency the setting is
        free to buy back.
        """
        jitter = cls._LIVENESS_POLL_JITTER
        poll_seconds = settings.settings.consumer_liveness_poll_seconds
        return poll_seconds * random.uniform(1.0, 1.0 + jitter)

    @classmethod
    def _connection_is_down(cls) -> bool:
        """
        Whether the connector's shared AMQP connection is currently down.

        The load-bearing check is the ``connected`` event
        (``AbstractConnection.connected: asyncio.Event``), NOT
        ``is_closed``. ``is_closed`` resolves only on an explicit local
        ``close()``, so a broker-side drop leaves a RobustConnection
        reading ``is_closed=False`` while it is plainly not connected
        (verified against the pinned aio-pika: after a blip,
        ``is_closed=False connected=False``). aio-pika clears
        ``connected`` on every disconnect and re-sets it once a
        reconnect attempt succeeds, which is exactly the liveness
        question being asked here. ``is_closed`` is still read, since it
        is the signal for a connection that is down for good.

        ``RobustConnection.reconnecting`` is deliberately NOT consulted:
        it is the reconnect lock, which stays held for a further
        ``reconnect_interval`` after a successful reconnect, so it reads
        True on a connection that is already back up.

        Read straight off the connector's connection handle because the
        connector exposes no public predicate for this, and its
        ``connection()`` accessor is unusable here -- it RECONNECTS as a
        side effect, which is the opposite of a question.
        """
        connection = cls.connector._connection
        if connection is None or connection.is_closed:
            return True
        return not connection.connected.is_set()

    @staticmethod
    def _channel_incarnation(queue: AbstractQueue) -> object | None:
        """
        Identify the channel incarnation a consumer is living on.

        Pool channels are ``RobustChannel``s: when the broker closes one
        (an ack-timeout enforcement, any other channel-fatal error, a
        connection blip) aio-pika reopens it in place within
        milliseconds, reusing the same wrapper object. Everything the
        stream held on the dead incarnation -- its consumer, its
        outstanding delivery tags -- died with it, but the wrapper's
        ``is_closed`` is back to False long before the next liveness poll
        a second later, so the wrapper alone cannot answer the question
        that matters: "did the channel our consumer was started on die?"
        The underlay CAN answer it. ``Channel._open`` builds a fresh
        underlay on every open, so a different object is a different
        incarnation, and comparing the current one against the one
        captured at consume start is the whole test.

        Read synchronously off ``Channel._channel`` rather than through
        the public ``get_underlay_channel()`` because the capture has to
        be ATOMIC with the consume it follows: on a RobustChannel that
        coroutine first awaits ``connection.ready()``, and a suspension
        point between the ``basic.consume`` and the capture would let the
        very close being guarded against land in the gap, pinning the
        wrong incarnation. An attribute read cannot suspend. (Same
        reasoning as ``_connection_is_down``, which reads the connector's
        connection handle directly.) The capture still runs a few event-loop
        turns after ConsumeOk, because ``_start_consuming_from_queue`` runs
        the consume in its own task and resumes its caller through
        ``asyncio.wait``. That gap is safe: a close that lands in it leaves
        the old underlay in ``Channel._channel``, because a reopen replaces
        it only after the ``Channel.Open``/``OpenOk`` round trip to the
        broker, which cannot finish within those turns. The rule above is
        unchanged: no await between the start's return and the capture.

        Reading a private attribute means the answer is best-effort, so
        it is read in a way that cannot RAISE: this runs at consume start
        for every stream, and a pinned-library change here must degrade
        the liveness check back to its coarser fallback rather than fail
        streams that would otherwise work.

        :param queue: The queue whose channel is being identified.
        :return: An opaque identity for the channel's current
            incarnation, or None when there is none to identify -- an
            uninitialized channel, or a channel that no longer exposes
            its underlay. None means "unknown", and the liveness check
            then falls back to the wrapper's own closed state.
        """
        channel = getattr(queue, "channel", None)
        return getattr(channel, "_channel", None)

    @classmethod
    async def _raise_if_consumer_lost(
        cls,
        queue: AbstractQueue,
        consumer_tag: str,
        started_incarnation: object | None = None,
    ) -> None:
        """
        Terminate the stream if our AMQP consumer is no longer attached.

        The predicate is purely in-process — no broker round trip — so
        it is cheap enough to run on every idle poll. The consumer is
        lost if the channel incarnation it was started on is gone, or if
        our tag is absent from that same incarnation's consumer
        registry. That one predicate covers all four ways the consumer
        dies without the stream noticing: an ack-timeout channel kill,
        any other channel-fatal error, a connection blip, and a
        broker-initiated ``basic.cancel`` from the queue being deleted.
        Production declares queues with ``robust=False``, so aio-pika's
        channel recovery does NOT restore these consumers — the channel
        reopens with an empty registry and our tag stays absent.

        Only once the consumer is known lost do we pay for a broker
        round trip, to classify the cause: a deleted queue raises
        ``QueueNotFoundError`` (404 / NOT_FOUND) so the client knows to
        reprovision, while a surviving queue raises
        ``ConsumerCancelledError`` so the client knows to reconnect.

        Whether the channel died is captured HERE, at detection time,
        and carried on ``ConsumerCancelledError``, because it decides how
        the consume loops clean up (see ``_should_nack_outstanding``).
        It is an INCARNATION comparison, not a reading of the wrapper's
        ``is_closed``: measured against a live broker, an ack-timeout
        close is followed by a RobustChannel reopen ~75 ms later, so a
        poll on the ~1 s cadence reads ``is_closed`` False off a channel
        that is brand new. Believing that reading classified the flagship
        ack-timeout kill as a live-channel cancel, and cleanup then
        nacked delivery tags belonging to the dead incarnation — tags the
        broker had already requeued when it closed the channel — logging
        one caught ``ChannelInvalidStateError`` per outstanding delivery,
        up to ``durable_consumer_prefetch_count`` of them per timed-out
        client. ``channel_closed=False`` now means only what it says: a
        ``basic.cancel`` against a consumer whose channel is the SAME
        one it was started on, and whose deliveries are therefore still
        ours to nack.

        :param queue: The queue the consumer was started on.
        :param consumer_tag: The tag returned by ``basic.consume``.
        :param started_incarnation: The channel incarnation the consumer
            was started on, from ``_channel_incarnation``. None when the
            caller did not capture one, in which case the check degrades
            to the wrapper's current closed state and cannot tell a
            reopened channel from one that never closed.
        """
        # Every warning below names the queue, and this runs on non-durable
        # streams too, whose name embeds the reconnect token -- so the name
        # is redacted once here and the redacted form is what gets logged.
        log_name = redact_queue_name(queue.name)

        channel = queue.channel
        channel_closed = channel.is_closed
        if channel_closed:
            lost = True
        else:
            try:
                underlay = await channel.get_underlay_channel()
            except aio_pika.exceptions.ChannelInvalidStateError:
                # The channel is mid-reopen and has no underlay yet, so
                # it is certainly not carrying our consumer -- and the
                # incarnation our deliveries arrived on is already gone,
                # which is a channel close by any other name.
                lost = True
                channel_closed = True
            else:
                # Re-read the incarnation AFTER that await, not before:
                # the await is the only window in which the channel can
                # flip under us, and reading on the far side of it keeps
                # the registry lookup below and this comparison talking
                # about the same incarnation.
                reopened = (
                    started_incarnation is not None
                    and cls._channel_incarnation(queue) is not started_incarnation
                )
                if reopened:
                    # The wrapper reads open, but this is a NEW
                    # incarnation: the one the consumer was started on
                    # closed, and aio-pika reopened in place. That close
                    # took the consumer with it and requeued every
                    # delivery outstanding on it, so it is a channel
                    # death however healthy the wrapper looks now.
                    lost = True
                    channel_closed = True
                else:
                    lost = consumer_tag not in underlay.consumers

        if not lost:
            return

        if cls._connection_is_down():
            # The classifying round trip opens a temporary channel, and
            # `_assert_queue_exists` retries it three times a second
            # apart. Against a connection that is itself down that can
            # only fail, and the connection is shared by every stream on
            # the pod -- so this is precisely the case where the
            # classification storms the broker while it is least able to
            # answer. The cause is not in doubt anyway.
            logger.warning(
                "Consumer liveness check failed: consumer '%s' on queue "
                "'%s' is gone and the broker connection is down; ending "
                "the stream so the client reconnects",
                consumer_tag,
                log_name,
            )
            # The broker requeues every unacked delivery on a connection
            # it has lost, so the deliveries are already back on the
            # queue regardless of what this channel handle reports.
            raise ConsumerCancelledError(queue.name, channel_closed=True)

        try:
            await cls._assert_queue_exists(queue.name)
        except QueueNotFoundError:
            logger.warning(
                "Consumer liveness check failed: consumer '%s' is gone and "
                "queue '%s' no longer exists; ending the stream so the "
                "client reprovisions the queue",
                consumer_tag,
                log_name,
            )
            raise
        except Exception as exc:
            # `_assert_queue_exists` converts only a ChannelClosed into
            # QueueNotFoundError; a connection-level failure, an invalid
            # channel state or a timeout escapes as itself. Letting it
            # propagate would end the stream with a bare, unactionable
            # 500 and -- because it is not a consumer-loss type -- send
            # cleanup down the full cancel-and-nack path against a broker
            # that just failed to answer. The consumer is already known
            # lost at this point; only the cause is unknown, so it is
            # reported as a cancel and logged with the real error's
            # traceback (its frames, and its description, never the text of
            # an exception the service did not compose).
            safe_exceptions.log_exception(
                logger,
                logging.WARNING,
                "Consumer liveness check failed: consumer '%s' is gone and "
                "the check for queue '%s' could not reach the broker; "
                "ending the stream so the client reconnects",
                consumer_tag,
                log_name,
                exc=exc,
            )
            raise ConsumerCancelledError(
                queue.name, channel_closed=channel_closed
            ) from exc

        logger.warning(
            "Consumer liveness check failed: consumer '%s' is no longer "
            "registered on a live channel (broker cancel or channel close) "
            "while queue '%s' still exists; ending the stream so the client "
            "reconnects",
            consumer_tag,
            log_name,
        )
        raise ConsumerCancelledError(queue.name, channel_closed=channel_closed)
