# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Read and check the queue-policy hook's environment, and build its policies.

The hook's inputs are environment variables the chart sets. This module names
them, checks every value the hook would send, and builds the definitions of the
event-queue policy and the dead-letter-queue policy, all before the hook makes
any HTTP call, so a refused value never leaves one policy applied and the other
not.
"""

from __future__ import annotations

import os

from public_scripts.queue_policy_errors import PolicyApplyError

ENV_MANAGEMENT_URL = "QUEUE_POLICY_MANAGEMENT_URL"
ENV_MANAGEMENT_USERNAME = "QUEUE_POLICY_MANAGEMENT_USERNAME"
ENV_MANAGEMENT_PASSWORD = "QUEUE_POLICY_MANAGEMENT_PASSWORD"
# Absence is meaningful: the chart omits this variable when
# `policyHook.managementApi.vhost` is empty, which means "take the vhost from
# `ENV_RABBITMQ_URI`". A blank or whitespace-only value is treated the same way.
# A set value pins the vhost and is still cross-checked against the URI.
ENV_VHOST = "QUEUE_POLICY_VHOST"
ENV_NAME = "QUEUE_POLICY_NAME"
ENV_PATTERN = "QUEUE_POLICY_PATTERN"
ENV_PRIORITY = "QUEUE_POLICY_PRIORITY"
ENV_APPLY_TO = "QUEUE_POLICY_APPLY_TO"
ENV_DELIVERY_LIMIT = "QUEUE_POLICY_DELIVERY_LIMIT"
ENV_MESSAGE_TTL_MS = "QUEUE_POLICY_MESSAGE_TTL_MS"
ENV_MAX_LENGTH = "QUEUE_POLICY_MAX_LENGTH"
ENV_OVERFLOW = "QUEUE_POLICY_OVERFLOW"
# Absence is meaningful: the chart omits this variable entirely when
# `policyHook.policy.definition.expiresMs` is null, which means "ship no
# `expires` key". A zero would be rejected by the broker, so it is never sent.
ENV_EXPIRES_MS = "QUEUE_POLICY_EXPIRES_MS"
# Absence is meaningful here too, and it is the DEFAULT: the chart omits this
# variable unless an operator sets
# `policyHook.policy.definition.consumerTimeoutMs`, which means "ship no
# `consumer-timeout` key" and leaves the broker's own default in force. The
# policy is the only lever for this bound that can be retuned on a running
# cluster -- the queue argument of the same name is immutable once a queue
# exists, and a basic.consume argument is silently ignored.
ENV_CONSUMER_TIMEOUT_MS = "QUEUE_POLICY_CONSUMER_TIMEOUT_MS"
# The dead-letter-queue policy. Absence of ENV_DLQ_NAME is meaningful: the chart
# omits every ENV_DLQ_* variable when `policyHook.deadLetterPolicy.enabled` is
# false, which means "apply the event-queue policy only". A PRESENT but blank
# name is an error rather than "off", so a broken render cannot silently drop
# the policy. Its apply-to is ENV_APPLY_TO, shared with the event-queue policy.
ENV_DLQ_NAME = "QUEUE_POLICY_DLQ_NAME"
ENV_DLQ_PATTERN = "QUEUE_POLICY_DLQ_PATTERN"
ENV_DLQ_PRIORITY = "QUEUE_POLICY_DLQ_PRIORITY"
ENV_DLQ_DELIVERY_LIMIT = "QUEUE_POLICY_DLQ_DELIVERY_LIMIT"
# Optional, each omitted unless an operator sets the matching
# `policyHook.deadLetterPolicy.definition` value. Absence ships no key, so the
# dead-letter queue keeps the bound it was declared with. A set value can only
# LOWER that bound: on a numeric key RabbitMQ applies the lower of the queue
# argument and the policy value.
ENV_DLQ_MESSAGE_TTL_MS = "QUEUE_POLICY_DLQ_MESSAGE_TTL_MS"
ENV_DLQ_MAX_LENGTH = "QUEUE_POLICY_DLQ_MAX_LENGTH"
# The AMQP URI the SERVICE uses. It is the default source of the vhost (when
# `ENV_VHOST` is unset) and the cross-check for an explicit one, so the policies
# are aimed at the vhost the service actually consumes from. It carries the AMQP
# credential, so its value never appears in log or error text.
ENV_RABBITMQ_URI = "OMNI_EVENTS_RABBITMQ_URI"


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise PolicyApplyError(f"{name} must be set and non-empty")
    return value


def require_int_env(name: str) -> int:
    raw = require_env(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise PolicyApplyError(f"{name} must be an integer, got {raw!r}") from exc


def _require_delivery_limit() -> int:
    """Return the delivery limit, refusing a negative one before any HTTP call.

    The chart's render-time guard is the primary defense, but the hook is a
    plain entrypoint that anything can run with its own environment, and the
    value it guards against is a landmine rather than a preference: on RabbitMQ
    4.0.5-4.1.4 a matching ``delivery-limit: -1`` makes the policy-repair tick
    rewrite the queue config every 5 s, which resets the ``expires`` idle clock,
    so no queue ever auto-reaps and the whole point of the policy is silently
    lost (rabbitmq-server#14202).
    """
    delivery_limit = require_int_env(ENV_DELIVERY_LIMIT)
    if delivery_limit < 0:
        raise PolicyApplyError(
            f"{ENV_DELIVERY_LIMIT} is {delivery_limit}, but it must be >= 0. A "
            "negative delivery-limit triggers the RabbitMQ 4.0.5-4.1.4 "
            "policy-repair loop, which resets the expires idle clock every 5 "
            "seconds so abandoned queues never auto-reap. Refusing to apply "
            "the policies."
        )
    return delivery_limit


def _require_consumer_timeout() -> int:
    """Return the consumer timeout, refusing one below the upstream floor.

    The chart's render-time guard is the primary defense, but the hook is a
    plain entrypoint that anything can run with its own environment, and the
    value it guards against is a landmine rather than a preference: RabbitMQ
    documents values under 60000 ms (60 s) as unsupported but does not reject
    them, so a plain typo of ``0`` applies cleanly and then cancels every
    consumer on every durable queue the instant it takes a delivery -- a
    permanent kill/reconnect loop across all clients, with this fail-closed
    script still reporting success.

    Only the upstream hard floor is enforced. The softer ">= 300000 (5
    minutes)" recommendation stays guidance, because the safe value depends on
    client per-message processing time this script cannot see.
    """
    consumer_timeout = require_int_env(ENV_CONSUMER_TIMEOUT_MS)
    if consumer_timeout < 60000:
        raise PolicyApplyError(
            f"{ENV_CONSUMER_TIMEOUT_MS} is {consumer_timeout}, but it must be "
            ">= 60000 (60 seconds). RabbitMQ does not support a "
            "consumer-timeout below that, and a low value cancels healthy "
            "consumers mid-delivery -- at 0 it cancels every consumer on every "
            "durable queue immediately. Size it above "
            "durable_consumer_prefetch_count x your worst-case per-message "
            "processing time. Refusing to apply the policies."
        )
    return consumer_timeout


def build_definition() -> dict[str, int | str]:
    """Assemble the event-queue policy's definition from the environment."""
    definition: dict[str, int | str] = {
        "delivery-limit": _require_delivery_limit(),
        "message-ttl": require_int_env(ENV_MESSAGE_TTL_MS),
        "max-length": require_int_env(ENV_MAX_LENGTH),
        "overflow": require_env(ENV_OVERFLOW),
    }
    if os.environ.get(ENV_EXPIRES_MS, "").strip():
        definition["expires"] = require_int_env(ENV_EXPIRES_MS)
    if os.environ.get(ENV_CONSUMER_TIMEOUT_MS, "").strip():
        definition["consumer-timeout"] = _require_consumer_timeout()
    return definition


def _require_dead_letter_delivery_limit(event_queue_delivery_limit: int) -> int:
    """Return the dead-letter queue's delivery limit, refusing an unsafe one.

    A script-side copy of the chart's render guards, run before any HTTP call
    for the reason ``_require_delivery_limit`` gives.

    - A negative limit is refused: on RabbitMQ 4.0.5-4.1.4 a matching
      ``delivery-limit: -1`` sets off the policy-repair loop of
      rabbitmq-server#14202, which rewrites the queue's configuration every
      5 s.
    - A limit at or below the event-queue limit is refused. From RabbitMQ 4.3
      the limit is checked against a message's count of failed deliveries,
      and a dead letter carries the count it reached in its origin queue into
      the dead-letter queue. So a dead letter that hit the event-queue limit
      arrives already at that count, and a dead-letter-queue limit no higher
      than it could delete the dead letter on its first return.
    """
    delivery_limit = require_int_env(ENV_DLQ_DELIVERY_LIMIT)
    if delivery_limit < 0:
        raise PolicyApplyError(
            f"{ENV_DLQ_DELIVERY_LIMIT} is {delivery_limit}, but it must be >= 0. "
            "A negative delivery-limit sets off the RabbitMQ 4.0.5-4.1.4 "
            "policy-repair loop (rabbitmq-server#14202), which rewrites the "
            "dead-letter queue's configuration every 5 seconds. Use a large "
            "positive limit instead. Refusing to apply the policies."
        )
    if delivery_limit <= event_queue_delivery_limit:
        raise PolicyApplyError(
            f"{ENV_DLQ_DELIVERY_LIMIT} is {delivery_limit}, but it must be "
            f"greater than the event-queue delivery limit "
            f"({ENV_DELIVERY_LIMIT}={event_queue_delivery_limit}). From RabbitMQ "
            "4.3 a dead letter carries the failed-delivery count it reached in "
            "its origin queue into the dead-letter queue, so a limit no higher "
            "than the event-queue limit could delete a dead letter on its first "
            "return. Refusing to apply the policies."
        )
    return delivery_limit


def _optional_positive_int_env(name: str) -> int | None:
    """Return the variable as an integer >= 1, or None when it is unset or blank.

    ``0`` is refused rather than sent: a ``message-ttl`` of 0 expires every
    dead letter the moment it arrives, and a ``max-length`` of 0 evicts it.
    """
    if not os.environ.get(name, "").strip():
        return None
    value = require_int_env(name)
    if value < 1:
        raise PolicyApplyError(
            f"{name} is {value}, but it must be >= 1 when set: 0 would remove "
            "every dead letter the moment it reaches the dead-letter queue. "
            "Leave it unset to keep the queue's own bound. Refusing to apply "
            "the policies."
        )
    return value


def build_dead_letter_definition(event_queue_delivery_limit: int) -> dict[str, int]:
    """Assemble the dead-letter-queue policy's definition from the environment.

    Only ``delivery-limit``, plus ``message-ttl`` and ``max-length`` when they
    are set. Never ``overflow``: on a quorum queue a policy's ``overflow``
    wins over the queue's own argument, so it would replace the dead-letter
    queue's ``drop-head``. Never ``expires``: the dead-letter queue must not
    be reaped while it is idle.

    :param event_queue_delivery_limit: The event-queue policy's delivery limit,
        which this limit must exceed.
    """
    definition = {
        "delivery-limit": _require_dead_letter_delivery_limit(
            event_queue_delivery_limit
        )
    }
    message_ttl = _optional_positive_int_env(ENV_DLQ_MESSAGE_TTL_MS)
    if message_ttl is not None:
        definition["message-ttl"] = message_ttl
    max_length = _optional_positive_int_env(ENV_DLQ_MAX_LENGTH)
    if max_length is not None:
        definition["max-length"] = max_length
    return definition
