# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Reading a live queue's ready message and consumer counts from the broker, for
the REAL-broker tests in this package.

``RobustChannel.declare_queue(name, passive=True)`` cannot be used for this.
For a queue that channel has already declared, it returns the queue object it
cached at that declaration without asking the broker, and that object holds
the count from that first declaration, which is 0 for a fresh queue however
many messages were published since.
"""

import asyncio

# How long to poll a queue's ready count for an expected message, and how
# often. The poll is only a guard: the publish before it is confirmed (the
# channels these tests use have publisher confirms) and the read follows it
# on the same channel, so the first read already sees the message. The loop
# sleeps only if that ordering ever fails to hold, and the bound keeps a
# message that never arrived from hanging the test.
READY_COUNT_TIMEOUT_S = 5.0
READY_COUNT_POLL_INTERVAL_S = 0.05


async def ready_count(channel, queue_name: str) -> int:
    """
    The queue's ready message count, read from the broker by a passive
    declare on the channel's underlying AMQP channel.

    A ready message is one waiting for delivery: a delivered message that is
    not yet settled is not counted, and a requeued one is. On the channel that
    acked or nacked a delivery, the count reflects that settlement, because
    that channel's settlements and this passive declare reach the queue's
    process in the order the channel sent them.
    """
    underlay = await channel.get_underlay_channel()
    declare_ok = await underlay.queue_declare(queue_name, passive=True)
    return declare_ok.message_count


async def consumer_count(channel, queue_name: str) -> int:
    """
    The number of consumers the broker has registered on the queue, read by a
    passive declare on the channel's underlying AMQP channel.

    A consumer cancelled on another channel is already gone from the count
    once its ``basic.cancel`` has been answered.
    """
    underlay = await channel.get_underlay_channel()
    declare_ok = await underlay.queue_declare(queue_name, passive=True)
    return declare_ok.consumer_count


async def wait_for_ready_count(channel, queue_name: str, expected: int) -> int:
    """
    Read the queue's ready count until it reaches ``expected`` or
    ``READY_COUNT_TIMEOUT_S`` passes, and return the last count read.

    For a count that should rise to ``expected``. After a confirmed publish on
    the same channel the first read returns it, so the loop is only a guard
    (see ``READY_COUNT_TIMEOUT_S``). To check that a queue is empty, read
    ``ready_count`` once at the point it must be.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + READY_COUNT_TIMEOUT_S
    while True:
        count = await ready_count(channel, queue_name)
        if count >= expected or loop.time() >= deadline:
            return count
        await asyncio.sleep(READY_COUNT_POLL_INTERVAL_S)
