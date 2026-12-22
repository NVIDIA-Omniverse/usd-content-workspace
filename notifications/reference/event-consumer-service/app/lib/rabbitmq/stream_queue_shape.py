# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The broker arguments of the two stream-queue API classes.

Both classes are declared broker-durable (``durable=True``) and non-exclusive;
only their arguments differ. A durable queue is a quorum queue with the
dead-letter exchange. A non-durable queue is a classic queue with a queue TTL
(``x-expires``), a shape chosen for three reasons:

- RabbitMQ 4.3 and later refuse a transient non-exclusive queue by default
  (the deprecated feature ``transient_nonexcl_queues``). The refusal is a 541
  INTERNAL_ERROR, which closes the whole AMQP connection, and every stream on
  the pod shares that connection.
- An exclusive queue would be tied to the one connection that declared it:
  another connection gets RESOURCE_LOCKED, and the queue is deleted when that
  connection closes. That breaks reconnect by token from another pod, and
  token sharing.
- ``x-queue-type: classic`` is named explicitly because the broker injects a
  vhost's ``default_queue_type`` into any durable non-exclusive declare that
  names no type. On a quorum-default vhost the queue would otherwise be a
  quorum queue, and the ``event-queue-limits`` policy (apply-to
  quorum_queues) would then put max-length and drop-head on it.
"""

from app.config import settings


def stream_queue_arguments(durable: bool) -> dict[str, str | int]:
    """
    Return the ``declare_queue`` arguments of a stream queue's API class.

    :param durable: Selects the API class, not the broker's ``durable`` flag,
        which is ``True`` for both classes.
    :returns: The quorum and dead-letter arguments for a durable queue, or the
        classic type and the ``non_durable_queue_ttl_seconds`` TTL, in
        milliseconds, for a non-durable one.
    """
    if durable:
        return {
            "x-queue-type": "quorum",
            "x-dead-letter-exchange": settings.settings.dead_letter_exchange_name,
            "x-dead-letter-routing-key": settings.settings.dead_letter_routing_key,
        }
    return {
        "x-queue-type": "classic",
        "x-expires": settings.settings.non_durable_queue_ttl_seconds * 1000,
    }
