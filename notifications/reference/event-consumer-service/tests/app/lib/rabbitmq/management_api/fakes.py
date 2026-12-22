# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The management API tests' fake HTTP session, its scripted outcomes and their
shared constants; pytest does not collect this module.
"""

import asyncio
import json
from types import SimpleNamespace

import aiohttp
import pytest

MANAGEMENT_URL = "http://broker.example.com:15672"
MANAGEMENT_USERNAME = "bindings-reader"
MANAGEMENT_PASSWORD = "reader-s3cret-password"
AMQP_URI = "amqp://svc:amqp-s3cret-password@broker.example.com:5672"

QUEUE_NAME = "event-queue:my-queue"
OTHER_QUEUE_NAME = "event-queue:another-queue"
EVENTS_EXCHANGE = "events"

# The default vhost "/" and the queue name's ":" both travel percent-encoded.
DEFAULT_VHOST_BINDINGS_URL = (
    f"{MANAGEMENT_URL}/api/bindings/%2F/e/events/q/event-queue%3Amy-queue"
)

KEY_A = "3aa53.ddece.e2fa5.0c606.*"
KEY_B = "3aa53.ddece.e2fa5.97aa0.*"


def row(
    routing_key,
    *,
    source=EVENTS_EXCHANGE,
    destination=QUEUE_NAME,
    destination_type="queue",
    arguments=None,
):
    """One entry of the management API's bindings listing."""
    return {
        "source": source,
        "vhost": "/",
        "destination": destination,
        "destination_type": destination_type,
        "routing_key": routing_key,
        "arguments": {} if arguments is None else arguments,
        "properties_key": routing_key,
    }


def ok(rows) -> SimpleNamespace:
    """A 200 answer carrying ``rows`` as its JSON body."""
    return answer(200, json.dumps(rows).encode())


def answer(status, body=b"") -> SimpleNamespace:
    return SimpleNamespace(status=status, body=body)


# An attempt that never answers, so only the per-attempt timeout ends it.
HANG = "hang"

# An attempt that answers 200 and then never finishes sending the body, so
# only the per-attempt timeout -- which has to cover reading the body as well
# as connecting -- ends it.
HANG_ON_READ = "hang-on-read"


class _FakeResponse:
    def __init__(self, status, body, hang_on_read=False):
        self.status = status
        self._body = body
        self._hang_on_read = hang_on_read

    async def read(self):
        if self._hang_on_read:
            await asyncio.Event().wait()
        return self._body


class _FakeRequest:
    """The async context manager ``session.get(...)`` returns."""

    def __init__(self, outcome):
        self._outcome = outcome

    async def __aenter__(self):
        if self._outcome == HANG:
            await asyncio.Event().wait()
        if self._outcome == HANG_ON_READ:
            return _FakeResponse(200, b"[]", hang_on_read=True)
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return _FakeResponse(self._outcome.status, self._outcome.body)

    async def __aexit__(self, *_exc_info):
        return False


class FakeSession:
    """
    Stands in for ``aiohttp.ClientSession``: answers each ``get`` with the next
    scripted outcome (an answer, an exception to raise, ``HANG`` or
    ``HANG_ON_READ``) and records the request it was given.
    """

    def __init__(self, *outcomes):
        self._outcomes = list(outcomes)
        self.requests = []

    def get(self, url, *, headers, ssl):
        self.requests.append(SimpleNamespace(url=url, headers=headers, ssl=ssl))
        return _FakeRequest(self._outcomes.pop(0))


# Every failure another attempt might not repeat, as the scripted outcome of
# one attempt. ``HANG`` and ``HANG_ON_READ`` run into the per-attempt timeout,
# the first while connecting and the second while reading the body.
RETRIED_FAULTS = [
    pytest.param(answer(429), id="429"),
    pytest.param(answer(500), id="500"),
    pytest.param(answer(502), id="502"),
    pytest.param(answer(503), id="503"),
    pytest.param(aiohttp.ClientConnectionError("connection reset"), id="dropped"),
    pytest.param(HANG, id="timeout"),
    pytest.param(HANG_ON_READ, id="timeout-reading-body"),
]


NOT_RETRIED_STATUSES = [401, 403, 404]


DEAD_LETTER_QUEUE = "events.dlq"
