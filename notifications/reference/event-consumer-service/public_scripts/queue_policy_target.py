# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Decide which vhost the queue policies target, and check it.

The vhost is either the one the operator set or the one the service's own AMQP
URI addresses. When that URI is set, the vhost is checked against it before any
policy is applied, so the policies are not aimed at a vhost the service never
consumes from.
"""

from __future__ import annotations

import logging
import os
import urllib.parse

from public_scripts.queue_policy_errors import PolicyApplyError
from public_scripts.queue_policy_inputs import (
    ENV_MANAGEMENT_URL,
    ENV_RABBITMQ_URI,
    ENV_VHOST,
)

# The hook's one logger name: every line the hook logs carries it, whichever
# of its modules logs it.
logger = logging.getLogger("apply_queue_policy")


def parse_amqp_uri(uri: str) -> tuple[str | None, str]:
    """Return the (host, vhost) an AMQP URI addresses.

    The vhost is the percent-decoded path with exactly ONE leading ``/``
    removed, so ``amqp://host//prod`` addresses the vhost ``/prod``. An empty
    path, or a bare ``/``, means the default vhost ``/``. This follows the
    service's AMQP client (aio-pika over aiormq), and matching it matters
    because this result chooses where the policies land when no vhost is set
    explicitly.

    Two URI shapes are known to diverge from the client, and neither is
    handled:

    - A double-encoded ``%252F``: aiormq decodes it twice, to ``/``, while
      this returns ``%2F``. Copying that quirk would only matter for a vhost
      literally named ``%2F``.
    - Dot segments: yarl, which aiormq parses with, normalizes
      ``amqp://host/a/../b`` to ``b`` and ``amqp://host/./x`` to ``x``, while
      ``urlsplit`` keeps them, so this returns ``a/../b`` and ``./x``.

    Every other shape matches the client.

    Raises ``ValueError`` (from ``urllib.parse.urlsplit``) on a malformed URI.
    """
    parsed = urllib.parse.urlsplit(uri)
    path = parsed.path.removeprefix("/")
    vhost = urllib.parse.unquote(path) if path else "/"
    return parsed.hostname, vhost


def _parse_service_uri(uri: str) -> tuple[str | None, str]:
    """``parse_amqp_uri`` for the service's URI, failing as a named error.

    The URI carries the AMQP credential, and some ``urlsplit`` errors quote the
    netloc (userinfo included), so neither the value nor the parser's message is
    passed on -- only the variable name.
    """
    try:
        return parse_amqp_uri(uri)
    except ValueError:
        raise PolicyApplyError(
            f"{ENV_RABBITMQ_URI} is not a valid AMQP URI, so the vhost the "
            "service consumes from cannot be determined. Check the rabbitmq_uri "
            "key of the Secret named by envSecretName."
        ) from None


def resolve_vhost() -> str:
    """Return the vhost the policies target.

    An explicit ``QUEUE_POLICY_VHOST`` wins (``cross_check_target`` still holds
    it against the service's URI). Otherwise the vhost is the one the service's
    own AMQP URI addresses, which is where its queues live (``parse_amqp_uri``
    names the two URI shapes where the parse diverges from the AMQP client).
    With neither available there is nothing safe to target, so this fails
    before any HTTP call.
    """
    explicit = os.environ.get(ENV_VHOST, "").strip()
    if explicit:
        return explicit

    uri = os.environ.get(ENV_RABBITMQ_URI, "").strip()
    if not uri:
        raise PolicyApplyError(
            f"Cannot determine the vhost: {ENV_VHOST} and {ENV_RABBITMQ_URI} are "
            "both unset or empty. Set policyHook.managementApi.vhost, or make "
            "sure the Secret named by envSecretName has a non-empty rabbitmq_uri "
            "key (the vhost is then taken from that URI)."
        )

    _, vhost = _parse_service_uri(uri)
    logger.info(
        "%s is unset or empty; using vhost %r from the service's AMQP URI (%s).",
        ENV_VHOST,
        vhost,
        ENV_RABBITMQ_URI,
    )
    return vhost


def _management_url_host(management_url: str) -> str | None:
    """The host name in ``QUEUE_POLICY_MANAGEMENT_URL``, failing as a named error.

    The URL is the operator's and may carry userinfo, and some ``urlsplit``
    errors quote the netloc (userinfo included), so neither the value nor the
    parser's message is passed on -- only the variable name.
    """
    try:
        return urllib.parse.urlsplit(management_url).hostname
    except ValueError:
        raise PolicyApplyError(
            f"{ENV_MANAGEMENT_URL} is not a valid URL, so the management API "
            "cannot be addressed. Check policyHook.managementApi.baseUrl."
        ) from None


def cross_check_target(vhost: str, management_url: str) -> None:
    """Fail if the policies target a vhost the service does not consume from.

    "Applied successfully to the wrong vhost" is otherwise completely silent:
    the PUT succeeds, the Job goes green, and no queue is ever bounded. Host
    mismatch is only a warning -- a managed broker legitimately serves its
    management API from a different hostname than its AMQP endpoint.

    When the vhost was derived from the URI (``resolve_vhost``), the vhost
    comparison always matches and only the host check does any work.
    """
    uri = os.environ.get(ENV_RABBITMQ_URI, "").strip()
    if not uri:
        # Reachable only with an explicit vhost: without one, `resolve_vhost`
        # has already failed on the missing URI.
        logger.warning(
            "%s is not set; skipping the vhost cross-check.", ENV_RABBITMQ_URI
        )
        return

    amqp_host, amqp_vhost = _parse_service_uri(uri)
    if amqp_vhost != vhost:
        raise PolicyApplyError(
            f"vhost mismatch: the policies target {vhost!r} but the service's "
            f"AMQP URI consumes from {amqp_vhost!r}. Applying them would bound "
            "a vhost the service never uses. Fix "
            "policyHook.managementApi.vhost, or leave it empty to apply the "
            "policies to the vhost in the service's AMQP URI."
        )

    management_host = _management_url_host(management_url)
    if amqp_host and management_host and amqp_host != management_host:
        logger.warning(
            "Management API host %s differs from the AMQP host %s. This is "
            "normal for a managed broker, but check it is the same cluster.",
            management_host,
            amqp_host,
        )
