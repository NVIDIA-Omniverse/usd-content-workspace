# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Calls to the RabbitMQ management HTTP API, for the REAL-broker tests in this
package.

The API is reached with the settings ``tests/conftest.py`` derives from the
AMQP URI (``http://<amqp host>:15672``, the AMQP userinfo or ``guest``) unless
the environment sets them. ``management_request`` sends the path its caller
gives it and adds no vhost. ``vhost_segment()`` quotes the vhost that URI
names, so a caller that builds a vhost-scoped path with it reads the same
broker and vhost its AMQP connection uses.

Named apart from ``app.lib.rabbitmq.management_api``, the service's own
reader, which a test may import beside this module.
"""

import asyncio
import json
import urllib.parse

import aiohttp
import pytest

from app.config import settings
from public_scripts.apply_queue_policy import parse_amqp_uri
from tests.integration_tests.rabbitmq.conftest import _live_broker_required

# Per management call. Generous against a loaded CI broker.
MANAGEMENT_TIMEOUT_S = 10.0


def vhost_segment() -> str:
    """The AMQP URI's vhost, quoted for a management API path."""
    return urllib.parse.quote(
        parse_amqp_uri(settings.settings.rabbitmq_uri)[1], safe=""
    )


async def management_request(
    session, method, path, body=None, auth=None
) -> tuple[int, object]:
    """
    One management API call, returning ``(status, parsed body)``.

    A status that is not 2xx is returned rather than raised, because a 404 or a
    401 is an answer the caller checks. A failure to reach the API raises
    ``aiohttp.ClientError``, and a call that takes longer than
    ``MANAGEMENT_TIMEOUT_S`` raises ``TimeoutError``.

    :param body: A JSON-serialisable request body, or ``None`` for none.
    :param auth: An ``aiohttp.BasicAuth`` to use instead of the configured
        credential.
    """
    live = settings.settings
    auth = auth or aiohttp.BasicAuth(
        live.rabbitmq_management_username,
        live.rabbitmq_management_password.get_secret_value(),
    )
    async with asyncio.timeout(MANAGEMENT_TIMEOUT_S):
        async with session.request(
            method,
            f"{live.rabbitmq_management_url.rstrip('/')}{path}",
            auth=auth,
            data=None if body is None else json.dumps(body),
            headers={"content-type": "application/json"},
        ) as response:
            raw = await response.read()
            return response.status, (json.loads(raw) if raw else None)


async def require_management_api(session, needed_for: str) -> None:
    """
    Fail (CI) or skip (dev box) unless the management API answers.

    ``OMNI_EVENTS_REQUIRE_LIVE_BROKER`` decides which, as it does for the AMQP
    connection (see this package's ``conftest.py``).

    :param needed_for: Why the calling module needs the API, completing
        "the management API is required here, because ...", so the skip or
        failure names what the module could not do.
    """
    base_url = settings.settings.rabbitmq_management_url
    try:
        status, _body = await management_request(session, "GET", "/api/overview")
    except (aiohttp.ClientError, TimeoutError) as exc:
        problem = f"RabbitMQ management API unreachable at {base_url!r} ({exc!r})"
    else:
        if status == 200:
            return
        problem = f"RabbitMQ management API at {base_url!r} answered HTTP {status}"

    if _live_broker_required():
        pytest.fail(
            f"{problem}; a live broker with the management plugin is required "
            f"here, because {needed_for}"
        )
    pytest.skip(
        f"{problem}. The management API is required here, because "
        f"{needed_for}. Enable the management plugin, or point "
        "OMNI_EVENTS_RABBITMQ_MANAGEMENT_URL at a broker that has it."
    )
