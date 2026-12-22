# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The queue shape a synthetic live-broker rig declares for a stream-like queue
that must go away with its consumer.

RabbitMQ 4.3 and later refuse a transient (``durable=False``) non-exclusive
queue by default (the deprecated feature ``transient_nonexcl_queues``). The
refusal is a 541 INTERNAL_ERROR, which closes the whole AMQP connection, so a
rig that declared that shape would fail on such a broker before measuring
anything.

This shape matches the one production declares for a non-durable stream's
queue (``app/lib/rabbitmq/stream_queue_shape.py``) on every axis the 4.3 check
and the queue type depend on: it is broker-durable, non-exclusive, explicitly
``classic``, and has an ``x-expires``. It differs from production on purpose
in two ways:

- It keeps ``auto_delete``. That is these rigs' cleanup, and for the
  channel-fatal rig it is part of the mechanism being measured: the queue
  vanishes with its consumer and is re-declared by the robust restore.
- Its ``x-expires`` is a long backstop rather than production's reconnect
  grace (20 s by default), which could expire a queue mid-episode.

The backstop covers a run killed between the declare and the first consume.
``auto_delete`` does not reap such a queue, because the broker auto-deletes a
classic queue only once it has had a consumer (``should_auto_delete`` in
``rabbit_amqqueue_process.erl``, which returns false while
``has_had_consumers`` is false, as of RabbitMQ 4.3.7).
"""

# Long enough that it can never fire during an episode, short enough that a
# killed run does not strand a broker-durable queue for long. The same backstop
# test_consumer_liveness.py and test_connection_blip_stampede.py use.
RIG_QUEUE_EXPIRES_MS = 10 * 60 * 1000


def rig_queue_kwargs() -> dict:
    """
    Return the ``declare_queue`` keyword arguments of a rig's stream-like queue.

    A fresh dict is built on every call, so a caller that edits the result
    cannot change the shape another declare receives.

    :returns: ``durable``, ``auto_delete`` and ``arguments`` for
        ``declare_queue``, to be passed as ``**rig_queue_kwargs()``.
    """
    return {
        "durable": True,
        "auto_delete": True,
        "arguments": {"x-queue-type": "classic", "x-expires": RIG_QUEUE_EXPIRES_MS},
    }
