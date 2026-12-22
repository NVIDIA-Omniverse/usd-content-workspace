# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Apply the queue bounds policies through the RabbitMQ management API.

Two policies, each matched to its queues by name:

- The **event-queue policy** bounds the durable event queues
  (``QUEUE_POLICY_NAME`` and the variables after it).
- The **dead-letter-queue policy** gives the dead-letter queue a delivery limit
  of its own (``QUEUE_POLICY_DLQ_NAME`` and the variables after it). It is
  applied only when ``QUEUE_POLICY_DLQ_NAME`` is present. Without a limit,
  RabbitMQ 4.x applies its default of 20 to a quorum queue, and the
  dead-letter queue has no dead-letter exchange of its own, so a dead letter
  whose returns reach that limit is deleted without notice. Before RabbitMQ 4.3
  every return counts, including an operator's LEAVE and the end of a browse
  session.

Run by the chart's ``post-install,post-upgrade`` hook Job
(``templates/queue-policy-hook-job.yaml``), which supplies every parameter as an
environment variable. The Job runs the service image, so this module ships in
that image rather than in a ConfigMap: there it is unit-tested, linted, and
versioned in lockstep with the service, and it lands in the published source
mirror (``public_scripts/``) that customers read. (The image being distroless
rules out a shell-*script* ConfigMap in particular; a ConfigMap-mounted Python
file would run fine without a shell.)

Queue arguments are immutable once a queue exists, so the bounds are carried by
broker *policies* -- the only form that can be retuned on a running cluster, and
the only one that reaches a queue that already exists, along with the messages
in it. The management HTTP API is the only reach that also works against a
managed broker (no node or Erlang access), which is why it is used instead of
``rabbitmqctl``.

Failure is loud by design: a non-zero exit fails the Job, which fails the Helm
release, rather than leaving a cluster silently running without the bounds.

The input checks and policy definitions live in ``queue_policy_inputs``, the
vhost target and its cross-check in ``queue_policy_target``, the check for
other policies that match the dead-letter queue in ``queue_policy_competitors``,
and ``PolicyApplyError``, the error the hook raises, in ``queue_policy_errors``,
all beside this module. This module re-exports their public names, so
``public_scripts.apply_queue_policy.<name>`` and the
``python -m public_scripts.apply_queue_policy`` command stay as they are. Those
modules never import this one: it runs as ``__main__``, and an import would load
a second copy of it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import urllib.parse

import certifi
import urllib3
from notification_common.config.logging_config import configure_logging
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_random_exponential,
)

from public_scripts.queue_policy_competitors import (
    literal_queue_name,
    warn_about_competing_dead_letter_policies,
)
from public_scripts.queue_policy_errors import PolicyApplyError
from public_scripts.queue_policy_inputs import (
    ENV_APPLY_TO,
    ENV_CONSUMER_TIMEOUT_MS,
    ENV_DELIVERY_LIMIT,
    ENV_DLQ_DELIVERY_LIMIT,
    ENV_DLQ_MAX_LENGTH,
    ENV_DLQ_MESSAGE_TTL_MS,
    ENV_DLQ_NAME,
    ENV_DLQ_PATTERN,
    ENV_DLQ_PRIORITY,
    ENV_EXPIRES_MS,
    ENV_MANAGEMENT_PASSWORD,
    ENV_MANAGEMENT_URL,
    ENV_MANAGEMENT_USERNAME,
    ENV_MAX_LENGTH,
    ENV_MESSAGE_TTL_MS,
    ENV_NAME,
    ENV_OVERFLOW,
    ENV_PATTERN,
    ENV_PRIORITY,
    ENV_RABBITMQ_URI,
    ENV_VHOST,
    build_dead_letter_definition,
    build_definition,
    require_env,
    require_int_env,
)
from public_scripts.queue_policy_target import (
    cross_check_target,
    parse_amqp_uri,
    resolve_vhost,
)

__all__ = [
    "DEAD_LETTER_POLICY",
    "ENV_APPLY_TO",
    "ENV_CONSUMER_TIMEOUT_MS",
    "ENV_DELIVERY_LIMIT",
    "ENV_DLQ_DELIVERY_LIMIT",
    "ENV_DLQ_MAX_LENGTH",
    "ENV_DLQ_MESSAGE_TTL_MS",
    "ENV_DLQ_NAME",
    "ENV_DLQ_PATTERN",
    "ENV_DLQ_PRIORITY",
    "ENV_EXPIRES_MS",
    "ENV_MANAGEMENT_PASSWORD",
    "ENV_MANAGEMENT_URL",
    "ENV_MANAGEMENT_USERNAME",
    "ENV_MAX_LENGTH",
    "ENV_MESSAGE_TTL_MS",
    "ENV_NAME",
    "ENV_OVERFLOW",
    "ENV_PATTERN",
    "ENV_PRIORITY",
    "ENV_RABBITMQ_URI",
    "ENV_VHOST",
    "EVENT_QUEUE_POLICY",
    "PolicyApplyError",
    "TransientPolicyError",
    "apply_policy",
    "build_dead_letter_definition",
    "build_definition",
    "cross_check_target",
    "literal_queue_name",
    "main",
    "parse_amqp_uri",
    "policy_is_current",
    "read_policies",
    "resolve_vhost",
    "warn_about_competing_dead_letter_policies",
]

logger = logging.getLogger("apply_queue_policy")

# Retry budget. Sized so the WHOLE script -- every call, every attempt, every
# backoff wait -- finishes well inside the Job's `activeDeadlineSeconds`
# (default 270 in values.yaml). If it did not, a stalling broker would get the
# pod killed as DeadlineExceeded before the script could log why, which is the
# one diagnostic an operator actually needs:
#
#   per attempt      4 s connect + 8 s read                       =  12 s
#   per call         3 attempts + backoff waits of 1 s and 2 s    =  39 s
#   whole script     list GET (fails open), then one PUT per
#                    policy that differs (_MAX_CALLS calls)       = 117 s
#
# The bound is deliberately per-call rather than global: the GET can burn its
# full budget and still fall through to the PUTs (see `read_policies`), so the
# budgets add.
_MAX_ATTEMPTS = 3
_MAX_BACKOFF_SECONDS = 2
_TIMEOUT = urllib3.Timeout(connect=4.0, read=8.0)
# The most management-API calls one run makes: the list GET, then a PUT for each
# of the two policies. The chart's deadline is sized against this number.
_MAX_CALLS = 3

# Module-level tuple so the `except` below stays a name, not an inline
# `except (A, B):` that Black 25 strips parens from on py3.14 (see b.8qg).
_JSON_PARSE_EXC = (ValueError, TypeError)

# How many characters of each of the management API's refusal fields
# (``error`` and ``reason``) an error line quotes.
_REFUSAL_FIELD_LIMIT = 500


# How each policy is named in log and error lines.
EVENT_QUEUE_POLICY = "event-queue policy"
DEAD_LETTER_POLICY = "dead-letter-queue policy"


class TransientPolicyError(PolicyApplyError):
    """A management-API call failed in a way that is worth retrying."""


def _describe(kind: str, name: str | None = None) -> str:
    """``the <kind>``, with the policy's name when it is known."""
    return f"the {kind} {name!r}" if name else f"the {kind}"


@contextlib.contextmanager
def _concerning(policy: str):
    """Attribute a ``PolicyApplyError`` raised inside the block to ``policy``.

    An error that already names its policy keeps it.
    """
    try:
        yield
    except PolicyApplyError as exc:
        if exc.policy is None:
            exc.policy = policy
        raise


def _pool_manager() -> urllib3.PoolManager:
    # Certificate verification is deliberately NOT bypassed: this call carries
    # a broker administrator credential.
    return urllib3.PoolManager(
        cert_reqs="CERT_REQUIRED", ca_certs=certifi.where(), retries=False
    )


@retry(
    stop=stop_after_attempt(_MAX_ATTEMPTS),
    wait=wait_random_exponential(multiplier=1, max=_MAX_BACKOFF_SECONDS),
    retry=retry_if_exception_type(TransientPolicyError),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def _request(
    pool: urllib3.PoolManager,
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None = None,
) -> urllib3.HTTPResponse:
    try:
        response = pool.request(
            method, url, headers=headers, body=body, timeout=_TIMEOUT
        )
    except urllib3.exceptions.HTTPError as exc:
        # The class name only: a transport error's text is urllib3's, not
        # this script's, and can quote the URL it was given.
        raise TransientPolicyError(
            f"{method} {_loggable_url(url)} failed ({type(exc).__name__})"
        ) from exc
    if response.status == 429 or response.status >= 500:
        raise TransientPolicyError(
            f"{method} {_loggable_url(url)} returned HTTP {response.status}"
        )
    return response


def _loggable_url(url: str) -> str:
    """The URL without its userinfo, query or fragment, for error and log text.

    ``QUEUE_POLICY_MANAGEMENT_URL`` is the operator's, and a credential written
    into it must not reach the Job's log. Never raises: a URL that cannot be
    parsed is named as such.
    """
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "<unparseable URL>"
    host = parsed.netloc.rpartition("@")[2]
    return urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, "", ""))


def read_policies(
    pool: urllib3.PoolManager, url: str, headers: dict[str, str]
) -> dict[str, dict[str, object]]:
    """Return the vhost's regular policies, keyed by name, in one list GET.

    Any read failure returns an empty mapping, so every policy is PUT --
    fail-closed on the apply. A 404 (no such vhost) and any other non-200
    status land here too; the PUT then reports the real failure.
    """
    try:
        response = _request(pool, "GET", url, headers)
    except TransientPolicyError as exc:
        logger.warning(
            "Could not read the existing policies (%s); applying every policy.",
            exc,
        )
        return {}
    if response.status != 200:
        return {}
    try:
        listed = json.loads(response.data)
    except _JSON_PARSE_EXC:
        return {}
    if not isinstance(listed, list):
        return {}
    return {
        entry["name"]: entry
        for entry in listed
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
    }


def policy_is_current(existing: object, desired: dict[str, object]) -> bool:
    """Return True when ``existing`` is exactly the desired policy.

    Applying a policy resets every matched queue's ``expires`` idle clock, so an
    unconditional PUT on a deploy cadence shorter than ``expires`` would keep
    abandoned queues alive forever and auto-reap would never fire. A policy
    that already matches is therefore never PUT again.

    :param existing: The broker's entry of the same name from
        ``read_policies``, or None when it has none (or the read failed), which
        is never current.

    The comparison is *semantic equality*, in both directions, over the four
    fields this chart owns: ``pattern``, ``apply-to``, ``priority``, and the
    whole ``definition`` object. ``definition`` is compared as parsed JSON, so
    key order cannot matter, and by exact equality, so a key an operator added
    by hand inside the chart's own policy is a difference and gets reverted --
    the chart's declared state wins. Only TOP-LEVEL fields the broker echoes
    back but never received (``vhost``, ``name``, and whatever a future release
    adds) are ignored; treating those as differences would re-PUT on every
    deploy and defeat the idle-clock guard above.
    """
    if not isinstance(existing, dict):
        return False
    if existing.get("definition") != desired["definition"]:
        # `!=` on two parsed dicts is exact: set-of-keys AND values. An extra
        # definition key an operator added by hand, a missing one, or a retuned
        # value all read as a difference -- there is no subset check here.
        return False
    return all(
        existing.get(key) == value
        for key, value in desired.items()
        if key != "definition"
    )


def _put_policy(
    pool: urllib3.PoolManager,
    url: str,
    headers: dict[str, str],
    desired: dict[str, object],
) -> None:
    response = _request(pool, "PUT", url, headers, json.dumps(desired).encode())
    if response.status not in (200, 201, 204):
        raise PolicyApplyError(
            f"PUT {_loggable_url(url)} returned HTTP {response.status}: "
            f"{_describe_refusal(response.data)}"
        )


def _describe_refusal(body: bytes | None) -> str:
    """The management API's reason for refusing a request, for error text.

    The API answers a refusal with a JSON object whose ``error`` and ``reason``
    fields say why, for a policy PUT usually what was wrong with the policy
    the operator configured. Only those two fields are used, each cut to
    ``_REFUSAL_FIELD_LIMIT`` characters and quoted, never the raw body. A body
    that is not a JSON object with at least one of them as a string is
    described by its size alone. Never raises.
    """
    body = body or b""
    try:
        refusal = json.loads(body)
    except Exception:
        # Any exception, not only a parse error: deeply nested JSON raises
        # RecursionError, and this runs while reporting another failure.
        refusal = None
    fields = []
    if isinstance(refusal, dict):
        for name in ("error", "reason"):
            value = refusal.get(name)
            if isinstance(value, str):
                fields.append(f"{name} {value[:_REFUSAL_FIELD_LIMIT]!r}")
    if not fields:
        return f"unparseable response ({len(body)} bytes)"
    return ", ".join(fields)


def apply_policy() -> None:
    """Apply the event-queue policy and, when configured, the DLQ policy.

    Every input is read and checked before the first HTTP call, so a refused
    value never leaves one policy applied and the other not. The policies are
    then read in one list GET and each one that differs is PUT, the
    event-queue policy first. A failed PUT stops the run, so a failed
    dead-letter-queue PUT can follow a successful event-queue PUT; the release
    fails either way, and the next deploy applies whichever is still missing.

    Between the read and the PUTs, when the dead-letter-queue policy is
    configured, every other policy the read returned that also matches the
    dead-letter queue is reported at WARNING
    (``warn_about_competing_dead_letter_policies``). That changes nothing
    applied and makes no further call.
    """
    base_url = require_env(ENV_MANAGEMENT_URL).rstrip("/")
    vhost = resolve_vhost()
    apply_to = require_env(ENV_APPLY_TO)

    with _concerning(_describe(EVENT_QUEUE_POLICY)):
        event_queue_name = require_env(ENV_NAME)
    event_queue = _describe(EVENT_QUEUE_POLICY, event_queue_name)
    with _concerning(event_queue):
        definition = build_definition()
        policies: list[tuple[str, str, dict[str, object]]] = [
            (
                event_queue,
                event_queue_name,
                {
                    "pattern": require_env(ENV_PATTERN),
                    "apply-to": apply_to,
                    "priority": require_int_env(ENV_PRIORITY),
                    "definition": definition,
                },
            )
        ]

    # The DLQ policy's description and body, when it is configured, for the
    # check of other policies that match the dead-letter queue.
    dead_letter_policy: tuple[str, dict[str, object]] | None = None
    if ENV_DLQ_NAME in os.environ:
        with _concerning(_describe(DEAD_LETTER_POLICY)):
            dead_letter_name = require_env(ENV_DLQ_NAME)
            if dead_letter_name == event_queue_name:
                # Policies are keyed by name, so the dead-letter PUT would
                # overwrite the event-queue policy and strip the event queues
                # of their bounds while the run reports success.
                raise PolicyApplyError(
                    f"{ENV_DLQ_NAME} and {ENV_NAME} are both "
                    f"{dead_letter_name!r}, but they must differ: the "
                    "dead-letter-queue policy would overwrite the event-queue "
                    "policy, and every event queue would lose its bounds. Set "
                    "policyHook.deadLetterPolicy.name to a name of its own. "
                    "Refusing to apply the policies."
                )
        dead_letter = _describe(DEAD_LETTER_POLICY, dead_letter_name)
        with _concerning(dead_letter):
            policies.append(
                (
                    dead_letter,
                    dead_letter_name,
                    {
                        "pattern": require_env(ENV_DLQ_PATTERN),
                        "apply-to": apply_to,
                        "priority": require_int_env(ENV_DLQ_PRIORITY),
                        "definition": build_dead_letter_definition(
                            definition["delivery-limit"]
                        ),
                    },
                )
            )
        dead_letter_policy = (dead_letter, policies[-1][2])
    else:
        logger.info(
            "%s is not set; applying %s only.",
            ENV_DLQ_NAME,
            event_queue,
        )

    cross_check_target(vhost, base_url)

    quoted_vhost = urllib.parse.quote(vhost, safe="")
    username = require_env(ENV_MANAGEMENT_USERNAME)
    password = require_env(ENV_MANAGEMENT_PASSWORD)
    headers = urllib3.util.make_headers(basic_auth=f"{username}:{password}")
    headers["content-type"] = "application/json"

    pool = _pool_manager()
    existing = read_policies(pool, f"{base_url}/api/policies/{quoted_vhost}", headers)
    if dead_letter_policy is not None:
        warn_about_competing_dead_letter_policies(
            existing,
            frozenset(name for _, name, _ in policies),
            *dead_letter_policy,
            vhost,
        )

    for described, name, desired in policies:
        if policy_is_current(existing.get(name), desired):
            logger.info(
                "%s on vhost %r already matches; skipping the PUT, because "
                "re-applying a policy reconfigures every queue it matches and "
                "resets their expires idle clocks.",
                described[0].upper() + described[1:],
                vhost,
            )
            continue
        quoted_name = urllib.parse.quote(name, safe="")
        url = f"{base_url}/api/policies/{quoted_vhost}/{quoted_name}"
        with _concerning(described):
            _put_policy(pool, url, headers, desired)
        logger.info("Applied %s on vhost %r: %s", described, vhost, desired)


def main() -> int:
    # The service's shared logging setup, so the Job's lines follow the
    # operator's choice of text or JSON (OMNI_EVENTS_STRUCTURED_LOGGING) and
    # name the service the chart names (OMNI_EVENTS_SERVICE_NAME), as the
    # service's and the autoscaler's lines do. The Job never traces, so its
    # lines carry no trace fields.
    configure_logging(level="INFO", trace_context=False)
    try:
        apply_policy()
    except PolicyApplyError as exc:
        logger.error("Failed to apply %s: %s", exc.policy or "the policies", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
