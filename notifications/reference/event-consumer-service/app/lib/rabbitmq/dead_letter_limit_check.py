# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Warn when the dead-letter queue has no delivery limit of its own.

The dead-letter queue is a quorum queue declared with no ``x-delivery-limit``
and no dead-letter exchange. Its delivery limit is meant to come from a broker
policy (the Helm chart's dead-letter-queue policy). Without one, RabbitMQ 4.x
applies a default limit of 20 to the queue, and a dead letter whose returns
reach it is deleted without notice. Before RabbitMQ 4.3 every return counts:
an operator's LEAVE, a replay that failed or found its origin queue gone, and
every dead letter still held when a browse session ends.

A deployment that runs without the chart's policy hook has to apply that
policy by hand, so :func:`warn_if_no_delivery_limit` runs in the background
whenever a dead-letter browse session opens and logs one WARNING when the
queue has neither the argument nor a policy that sets ``delivery-limit``. It
changes nothing, keeps no state, and never delays or ends the session. It
reads the queue through the RabbitMQ management API, so it runs only while
the ``rabbitmq_management_enabled`` switch is on; with the switch off it
returns at once, and nothing warns about a missing delivery limit.
"""

import logging

from app.config import settings
from app.lib.rabbitmq.management_api import get_check_read_slots, read_queue

logger = logging.getLogger(__name__)

# Where the operator guide's Dead-letter queue page tells an operator how to
# apply the policy.
_GUIDE_SECTION = "Retuning the bounds"


async def warn_if_no_delivery_limit() -> None:
    """
    Log one WARNING when the dead-letter queue has no delivery limit of its
    own. Warn only: it never raises (``asyncio.CancelledError`` aside), and
    it keeps no state, so every browse session checks again.

    The ManageDeadLetteredEvents handler starts it as a background task after
    the permission check and cancels it when the session ends, however it
    ends. While the ``rabbitmq_management_enabled`` switch is off it returns
    at once, with no read slot taken, no read and no log line: the check
    cannot be made without the management API. Otherwise it reads
    ``GET /api/queues/{vhost}/{name}`` with the service's read-only
    management credential, through the management API module's own
    connection pool, after taking one of its read slots -- the same pool and
    slots as the durable connect-time check, so it can hold up neither the
    service's other HTTP calls nor UpdateDurableQueue.

    The queue has a delivery limit of its own when its ``arguments`` carry
    ``x-delivery-limit`` or its ``effective_policy_definition`` carries
    ``delivery-limit``, whatever the value: the check is about whether a
    limit is configured at all, and a negative one means unlimited.

    It logs only at DEBUG, and does not warn, when it cannot tell: when the
    read fails for any reason, and when the answer has no
    ``effective_policy_definition`` -- the management API leaves that field
    out until it has collected the queue's first statistics, a few seconds
    after the queue is declared, so its absence says nothing about the
    policy.
    """
    if not settings.settings.rabbitmq_management_enabled:
        return

    queue_name = settings.settings.dead_letter_queue_name
    try:
        async with get_check_read_slots():
            queue = await read_queue(queue_name)
    except Exception as exc:
        logger.debug(
            "Could not read dead-letter queue '%s' to check its delivery limit: %s",
            queue_name,
            type(exc).__name__,
        )
        return

    if "effective_policy_definition" not in queue:
        logger.debug(
            "Dead-letter queue '%s' has no effective policy in the management "
            "API's answer yet; its delivery limit was not checked.",
            queue_name,
        )
        return

    if _has_key(queue.get("arguments"), "x-delivery-limit") or _has_key(
        queue["effective_policy_definition"], "delivery-limit"
    ):
        return

    logger.warning(
        "Dead-letter queue has no delivery limit of its own: queue '%s' has "
        "no x-delivery-limit argument and no policy in force on it sets "
        "delivery-limit. RabbitMQ 4.x then applies its default limit of 20, "
        "and once a dead letter's returns to the queue reach it, the dead "
        "letter is deleted without notice (before RabbitMQ 4.3 every return "
        "counts, including a LEAVE, a failed replay, and the end of a browse "
        "session). Apply a policy that sets delivery-limit to this queue -- "
        "the Helm chart's policy hook applies one through "
        "policyHook.deadLetterPolicy -- as described in the operator guide's "
        'Dead-letter queue page, "%s".',
        queue_name,
        _GUIDE_SECTION,
    )


def _has_key(mapping: object, key: str) -> bool:
    """
    Whether ``mapping`` is a JSON object holding ``key``. A value of any other
    shape is read as holding no keys, so an unexpected answer warns rather
    than raising.
    """
    return isinstance(mapping, dict) and key in mapping
