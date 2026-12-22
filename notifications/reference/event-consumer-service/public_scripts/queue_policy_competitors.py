# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Warn about other policies that match the dead-letter queue.

RabbitMQ applies only one regular policy to a queue, so another policy that
matches the dead-letter queue can displace the chart's dead-letter-queue policy
or lose to it. This check is warn-only: it logs each such policy and changes
nothing the hook applies.
"""

from __future__ import annotations

import logging
import re

# The hook's one logger name: every line the hook logs carries it, whichever
# of its modules logs it.
logger = logging.getLogger("apply_queue_policy")


# The characters that make a regex more than a literal string. A pattern whose
# body is free of them (or escapes them) names exactly one queue.
_REGEX_METACHARACTERS = frozenset(".^$*+?{}[]|()\\")

# The apply-to values under which a regular policy reaches a quorum queue. A
# policy with no apply-to is treated as `all`, RabbitMQ's default.
_APPLY_TO_COVERING_QUORUM_QUEUES = frozenset({"all", "queues", "quorum_queues"})


def literal_queue_name(pattern: str) -> str | None:
    """Return the one queue name an anchored literal pattern matches, or None.

    ``^events\\.dlq$`` gives ``events.dlq``. Any pattern that is not ``^``,
    then literal characters (a metacharacter only when backslash-escaped),
    then ``$``, gives None: it does not name a single queue, so there is no
    one name to check other policies against.
    """
    if len(pattern) < 3 or not pattern.startswith("^") or not pattern.endswith("$"):
        return None
    body = pattern[1:-1]
    name: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == "\\":
            # An escaped letter or digit is a class (`\d`) or an anchor (`\b`),
            # not a literal; a trailing backslash escapes the closing `$`.
            if index + 1 >= len(body) or body[index + 1].isalnum():
                return None
            name.append(body[index + 1])
            index += 2
            continue
        if char in _REGEX_METACHARACTERS:
            return None
        name.append(char)
        index += 1
    return "".join(name)


def warn_about_competing_dead_letter_policies(
    existing: dict[str, dict[str, object]],
    own_names: frozenset[str],
    dead_letter: str,
    desired: dict[str, object],
    vhost: str,
) -> None:
    """Log a WARNING for each other regular policy that matches the DLQ.

    RabbitMQ applies only ONE regular policy to a queue: the one with the
    highest priority, with equal priorities resolved nondeterministically. So
    another policy that matches the dead-letter queue either loses to the
    chart's dead-letter-queue policy -- and stops applying there, so the
    queue's own bound, or a lower one the chart's policy sets, replaces any
    bound it lowered -- or displaces it, and unless it carries
    ``delivery-limit`` the queue is back at RabbitMQ's default of 20, where
    returned dead letters are deleted. Neither shows up anywhere else: the PUT
    succeeds and the Job goes green.

    Warn only: it never raises and changes no PUT decision. It reuses the
    policies the list GET already read, so it costs no call; when that read
    failed, ``existing`` is empty and nothing is logged. Operator policies are
    not read: they merge with a regular policy rather than displacing it.

    Patterns are evaluated with Python's ``re``, while RabbitMQ uses Erlang's.
    The two agree on ordinary patterns; one that Python cannot compile is
    reported as not evaluated rather than guessed at.

    :param existing: The vhost's regular policies from ``read_policies``.
    :param own_names: The names of the chart's own policies, which are skipped.
    :param dead_letter: How log lines name the chart's dead-letter-queue policy.
    :param desired: The dead-letter-queue policy as it is about to be applied.
    :param vhost: The vhost, for log lines.
    """
    queue = literal_queue_name(str(desired["pattern"]))
    if queue is None:
        logger.info(
            "The pattern of %s (%r) does not name a single queue, so other "
            "policies are not checked against it.",
            dead_letter,
            desired["pattern"],
        )
        return
    own_priority = desired["priority"]
    own_definition = desired["definition"]
    own_delivery_limit = (
        own_definition.get("delivery-limit")
        if isinstance(own_definition, dict)
        else None
    )

    for name, entry in sorted(existing.items()):
        if name in own_names:
            continue
        if entry.get("apply-to", "all") not in _APPLY_TO_COVERING_QUORUM_QUEUES:
            continue
        pattern = entry.get("pattern")
        priority = entry.get("priority", 0)
        if not isinstance(pattern, str) or not isinstance(priority, int):
            continue
        try:
            matches = re.search(pattern, queue) is not None
        except re.error:
            logger.warning(
                "Could not evaluate whether policy %r on vhost %r matches the "
                "dead-letter queue %r: its pattern %r is not a regex Python "
                "can compile (RabbitMQ evaluates it with Erlang's re). Check "
                "by hand that it does not displace %s.",
                name,
                vhost,
                queue,
                pattern,
                dead_letter,
            )
            continue
        if not matches:
            continue
        definition = entry.get("definition")
        if not isinstance(definition, dict):
            definition = {}
        _warn_about_one_competitor(
            name,
            priority,
            definition,
            dead_letter,
            own_priority,
            own_delivery_limit,
            queue,
            vhost,
        )


def _warn_about_one_competitor(
    name: str,
    priority: int,
    definition: dict,
    dead_letter: str,
    own_priority: object,
    own_delivery_limit: object,
    queue: str,
    vhost: str,
) -> None:
    """The WARNING for one other policy that matches the dead-letter queue.

    :param own_delivery_limit: The chart's dead-letter-queue policy's
        ``delivery-limit`` as configured, suggested as the value to copy.
    """
    if isinstance(own_priority, int) and own_priority > priority:
        bounds = [
            f"{key}={definition[key]}"
            for key in ("message-ttl", "max-length")
            if key in definition
        ]
        if bounds:
            # RabbitMQ applies the lower of the queue's argument and the policy
            # value, and this script does not know the arguments the queue was
            # declared with, so it cannot tell whether a value was lowering
            # anything; the wording covers both cases.
            advice = (
                f"Its bounds ({', '.join(bounds)}) stop applying to the "
                "dead-letter queue: where one was lower than the bound the "
                "queue was declared with, the queue's own bound now applies, "
                "unless the chart's policy sets a lower one. To keep a lowered "
                "TTL or length bound, set it in "
                "policyHook.deadLetterPolicy.definition.messageTtlMs or "
                f"maxLength, then delete policy {name!r} if it exists only for "
                "the dead-letter queue."
            )
        else:
            keys = ", ".join(sorted(definition)) or "none"
            advice = (
                f"The keys that no longer apply there: {keys}. If it exists only for "
                f"the dead-letter queue, delete policy {name!r}; otherwise "
                "narrow its pattern to leave the dead-letter queue out."
            )
        logger.warning(
            "Policy %r (priority %d) on vhost %r also matches the dead-letter "
            "queue %r, and %s (priority %s) outranks it, so none of its keys "
            "apply to the dead-letter queue. %s",
            name,
            priority,
            vhost,
            queue,
            dead_letter,
            own_priority,
            advice,
        )
        return

    if isinstance(own_priority, int) and own_priority < priority:
        situation = (
            f"outranks {dead_letter} (priority {own_priority}), so the chart's "
            "policy does not apply to the dead-letter queue. This one does, "
            "and"
        )
    else:
        situation = (
            f"has the same priority as {dead_letter}, so RabbitMQ applies one "
            "of the two to the dead-letter queue, and which one is not "
            "deterministic. While this one applies,"
        )
    if "delivery-limit" in definition:
        consequence = (
            f"its delivery-limit ({definition['delivery-limit']}) decides how "
            "many returns a dead letter survives. If that is lower than "
            f"intended, raise it, or lower the priority of policy {name!r} or "
            "narrow its pattern so the chart's policy applies."
        )
    else:
        consequence = (
            "it sets no delivery-limit, so RabbitMQ applies its default of 20 "
            "and deletes a dead letter, without notice, once its returns reach "
            "it (before RabbitMQ 4.3 every return counts, including a LEAVE "
            f"and the end of a browse session). Add delivery-limit to policy "
            f"{name!r} (the chart's dead-letter-queue policy uses "
            f"{own_delivery_limit}), or lower its priority or "
            "narrow its pattern so it no longer matches the dead-letter queue."
        )
    logger.warning(
        "Policy %r (priority %d) on vhost %r also matches the dead-letter queue "
        "%r and %s %s",
        name,
        priority,
        vhost,
        queue,
        situation,
        consequence,
    )
