# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Sample deliveries, bodies and helpers shared by the ``RabbitMQBase`` tests."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

from notification_common.storage.event_types import STORAGE_CREATED

from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from tests.fixtures.consumer_liveness import CONSUMER_LOSS_TIMEOUT_S


def storage_group(*folders: str, event_type: str = STORAGE_CREATED) -> FilterGroup:
    """One filter group watching ``folders`` with STARTS_WITH_LAZY filters."""
    filters = tuple(
        ResourceFilter(filter_type=FilterType.STARTS_WITH_LAZY, resource_id=folder)
        for folder in folders
    )
    return FilterGroup(event_type=event_type, filters=filters)


def binding_key(folder: str) -> str:
    """The single binding key a STORAGE_CREATED lazy filter on ``folder`` derives."""
    (key,) = binding_keys_from_filters([storage_group(folder)])
    return key


class MockAckableMessage:
    """Mock message with ack/nack/reject support for client acks tests."""

    def __init__(self, body, delivery_tag):
        self.body = body
        self.delivery_tag = delivery_tag
        self.ack = AsyncMock()
        self.nack = AsyncMock()
        self.reject = AsyncMock()

    # noinspection PyUnusedLocal
    @asynccontextmanager
    async def process(self, requeue=True):
        yield


#: The parsed body of the delivery whose broker operation is made to fail.
#: The authorization stand-ins key on it, so every other delivery stays
#: authorized. The unparseable-body site swaps in a body that is not JSON.
FAILING_MESSAGE = {"a": "the failing delivery"}
FAILING_BODY = b'{"a": "the failing delivery"}'
AUTHORIZED_BODY = b'{"a": "b"}'
REFUSED_EVENT_TYPE = "omni.storage.dir_deleted"
REFUSED_BODY = b'{"event_type": "omni.storage.dir_deleted", "resource_id": "/a/"}'


def refusal_skip_ack_fails(failing, failure):
    """
    The authorization check denies ``failing``, and its skip-ack raises.

    :returns: The authorization check to hand the loop.
    """
    failing.ack.side_effect = failure

    async def _authz(message):
        return message != FAILING_MESSAGE

    return _authz


#: A delivery body that is not JSON, so the parse guard skip-acks it.
UNPARSEABLE_BODY = b"not json"


async def error_ending_the_stream(generator):
    """
    Take the generator's next step and return the error that ended it.

    Returns None when the step produced a record instead, after closing the
    generator so its cleanup is still scheduled. The error is captured
    rather than asserted with ``pytest.raises`` because the cleanup
    assertions need the stream ended either way, and a wrong error type
    must still fail the type assertion by name rather than error the
    fixture.
    """
    try:
        await asyncio.wait_for(anext(generator), timeout=CONSUMER_LOSS_TIMEOUT_S)
    except Exception as exc:  # captured for the assertions, see above
        return exc
    await generator.aclose()
    return None


#: A non-storage event the real decision allows without asking a backend.
MARKER_MESSAGE = {"event_type": "test.marker", "resource_id": "marker"}


#: A user name, and folders whose paths carry it, as storage paths can.
SENTINEL_NAME = "sentinel-name"
SENTINEL_FOLDER = f"/Users/{SENTINEL_NAME}/"
SENTINEL_FOLDER_B = f"/Users/{SENTINEL_NAME}/b/"


def texts(records) -> str:
    """Every captured record's message and attributes, as one text."""
    return " ".join(f"{r.getMessage()} {r.__dict__}" for r in records)
