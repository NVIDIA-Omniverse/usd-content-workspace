# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The delivery buffer a consumer starts with, and the reclaim of a broker
consumer whose stream ended while the consumer was starting.

:class:`DeliveryBuffer` is the buffer the consumer's delivery callback feeds.
Its seal makes the drain that settles it final; see the class.

``RabbitMQBase._start_consuming_from_queue`` runs ``basic.consume`` as its own
task and waits for it without passing on its own cancellation, so a stream
cancellation never cancels the RPC. Cancelling it would make aiormq close the
whole pool channel, ending every other stream packed on it. The price is that
the RPC can complete after its stream is gone, registering a consumer that
nothing reads: it would take the queue's next deliveries and hold them
unacknowledged, and keep a non-durable queue's ``x-expires`` grace from ever
starting, until its channel closes.

:func:`reclaim_after_cancel` owns that late consumer. It runs in a background
task that waits for the start to finish, then cancels the consumer the start
registered and nacks, with requeue, every delivery it buffered meanwhile. A
start that failed leaves nothing to reclaim.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from aio_pika.abc import AbstractQueue

from app.lib.queue_names import redact_queue_name

logger = logging.getLogger(__name__)


class DeliveryBuffer(asyncio.Queue):
    """
    The buffer a consumer's delivery callback feeds, which can be sealed.

    A drain of the buffer (``RabbitMQBase._nack_prefetched_messages``) seals
    it first. From then on the delivery callback nacks, with requeue, every
    delivery that arrives instead of buffering it, because nothing reads the
    buffer once it has been drained. Such late deliveries are routine: aiormq
    and aio-pika each hand a delivery on through a scheduled task, so one the
    broker sent just ahead of its CancelOk reaches the callback a few
    event-loop turns after ``basic.cancel`` has returned, when the drain may
    already have run.

    Each delivery is therefore settled by exactly one of the two: one that
    arrived before the seal is in the buffer and the drain nacks it, and one
    that arrived after it never enters the buffer and the callback nacks it.
    None is settled twice, and none is left in a buffer nothing reads. The
    callback checks the seal and buffers in one step with no await between
    them, so no delivery can enter the buffer after the drain has started.

    Seal only after the consumer's ``basic.cancel`` has completed, or when the
    broker has already dropped the consumer. While the consumer is still
    registered, each delivery the callback nacks is redelivered to it at
    once, and nacked again.
    """

    def __init__(self) -> None:
        super().__init__()
        self.sealed = False

    def seal(self) -> None:
        """Make every later delivery bypass the buffer; see the class."""
        self.sealed = True


# Anchors reclaim tasks so the loop cannot drop one mid-flight: the stream
# that scheduled it is already gone, so nothing else references it. Each task
# discards itself on completion, which keeps the set bounded by the number of
# consumer starts still in flight for ended streams (typically zero).
_reclaim_tasks: set[asyncio.Task] = set()


def reclaim_after_cancel(
    start: asyncio.Task,
    queue: AbstractQueue,
    messages_queue: DeliveryBuffer,
    *,
    cancel_consumer: Callable[[str, AbstractQueue], Awaitable[None]],
    nack_prefetched: Callable[[DeliveryBuffer], Awaitable[None]],
) -> asyncio.Task:
    """
    Schedule the reclaim of the consumer that ``start`` registers.

    Call this from the ``except asyncio.CancelledError`` handler around the
    wait for the start, then re-raise. It never awaits, because under anyio (the
    REST surface) a cancelled task's cancellation is delivered again at every
    await, which would abandon an inline reclaim at its first one.

    The cancel and nack steps are injected rather than imported, so this
    module does not import ``consumer_lifecycle``, which imports it (its
    ``_start_consuming_from_queue`` is the caller). The caller passes its own
    ``_cancel_queue_consumer`` and ``_nack_prefetched_messages``. The reclaim
    never touches the channel pool: the stream's own cleanup still returns its
    channel checkout, once, possibly before the reclaim's ``basic.cancel`` is
    sent. That is safe, because a per-consumer cancel and per-tag nacks on an
    open channel affect no other consumer on it.

    :param start: The task running ``queue.consume(callback)``.
    :param queue: The queue the consumer is starting on.
    :param messages_queue: The buffer the consumer's callback feeds.
    :param cancel_consumer: Sends ``basic.cancel`` for a consumer tag; must log
                            rather than raise on failure.
    :param nack_prefetched: Seals the buffer, then nacks with requeue whatever
                            it holds; must log rather than raise on failure.
    :return: The reclaim task, already held in the module's registry.
    """
    task = asyncio.create_task(
        _reclaim(start, queue, messages_queue, cancel_consumer, nack_prefetched)
    )
    _reclaim_tasks.add(task)
    task.add_done_callback(_reclaim_tasks.discard)
    return task


async def _reclaim(
    start: asyncio.Task,
    queue: AbstractQueue,
    messages_queue: DeliveryBuffer,
    cancel_consumer: Callable[[str, AbstractQueue], Awaitable[None]],
    nack_prefetched: Callable[[DeliveryBuffer], Awaitable[None]],
) -> None:
    # asyncio.wait rather than awaiting the task itself: if this task is
    # cancelled (an event-loop shutdown), the wait ends without cancelling the
    # start, so this task never cancels the basic.consume RPC either.
    await asyncio.wait((start,))
    # Retrieving a failed start's exception keeps asyncio from reporting it as
    # never retrieved. A start that was cancelled or failed registered no
    # consumer, so there is nothing to reclaim.
    if start.cancelled() or start.exception() is not None:
        return

    consumer_tag = start.result()
    # The queue name is redacted because a non-durable name embeds the
    # stream's reconnect token.
    logger.debug(
        "Consumer on queue %s started after its stream ended; cancelling it "
        "and requeueing its buffered deliveries",
        redact_queue_name(queue.name),
    )
    # The consumer MUST be cancelled before the drain seals the buffer and
    # nacks. A delivery nacked while its consumer is still registered is
    # requeued and immediately redelivered to that same consumer. A delivery
    # sent just ahead of the CancelOk that reaches the callback after the
    # drain is nacked by the sealed callback (see DeliveryBuffer).
    await cancel_consumer(consumer_tag, queue)
    await nack_prefetched(messages_queue)
