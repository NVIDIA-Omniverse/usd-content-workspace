# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Both APIs accept exactly the same event types.

A type is accepted when it is a non-empty string of at most
`MAX_EVENT_TYPE_LENGTH` characters that fully matches `EVENT_TYPE_PATTERN`. Any
other type refuses the request: gRPC answers INVALID_ARGUMENT and REST answers
422. One table of types drives both transports, for a single and a batch
publish, so a rule that one API applies and the other does not fails a row.

The publisher is mocked, so no broker is needed. The wording of each refusal
is pinned per transport by the tests under tests/integration_tests/grpc and
tests/integration_tests/rest.
"""

from types import SimpleNamespace
from typing import Callable, NamedTuple

import grpc
import pytest
from grpc.aio import AioRpcError

from app.lib.limits import MAX_EVENT_TYPE_LENGTH
from app.lib.rabbitmq import publisher
from tests.conftest import OFF_GRAMMAR_TYPES
from tests.integration_tests.conftest import entry_point_params

from nvidia.omniverse.notifications.publisher.v1beta.event_publisher_pb2 import (
    BatchPublishEventsRequest,
    PublishEventRequest,
)

# Types both APIs publish.
ACCEPTED_TYPES = [
    # Upper and lower case letters, a digit, ".", "_" and "-".
    pytest.param("Storage.file_created-v2", id="every-character-class"),
    pytest.param(".", id="one-dot"),
    pytest.param("a" * MAX_EVENT_TYPE_LENGTH, id="maximum-length"),
]

# Types both APIs refuse.
REFUSED_TYPES = [
    pytest.param("a" * (MAX_EVENT_TYPE_LENGTH + 1), id="over-maximum"),
    pytest.param("", id="empty"),
    *OFF_GRAMMAR_TYPES,
]


class Operation(NamedTuple):
    """One publish operation, on both transports.

    `grpc` and `rest` each send a request carrying one event of the given type
    and return whether that transport refused it for its content.
    """

    grpc: Callable
    rest: Callable


async def _grpc_refuses(call) -> bool:
    """Await a gRPC call; return True for INVALID_ARGUMENT, False for OK.

    Any other status is re-raised, so a refusal for some other reason cannot
    pass as a refusal of the type.
    """
    try:
        await call
    except AioRpcError as error:
        if error.code() != grpc.StatusCode.INVALID_ARGUMENT:
            raise
        return True
    return False


def _rest_refuses(response) -> bool:
    """Return True for a 422 response, False for a 200; fail on any other."""
    assert response.status_code in (200, 422), response.text
    return response.status_code == 422


async def _grpc_publish(rig: SimpleNamespace, event_type: str) -> bool:
    return await _grpc_refuses(
        rig.stub.PublishEvent(
            PublishEventRequest(event=rig.grpc_event(event_type)),
            metadata=rig.metadata,
        )
    )


async def _grpc_batch_publish(rig: SimpleNamespace, event_type: str) -> bool:
    return await _grpc_refuses(
        rig.stub.BatchPublishEvents(
            BatchPublishEventsRequest(events=[rig.grpc_event(event_type)]),
            metadata=rig.metadata,
        )
    )


def _rest_publish(rig: SimpleNamespace, event_type: str) -> bool:
    return _rest_refuses(
        rig.client.post(
            "/api/v1beta/events",
            json={"event": rig.rest_event(event_type)},
            headers=rig.headers,
        )
    )


def _rest_batch_publish(rig: SimpleNamespace, event_type: str) -> bool:
    return _rest_refuses(
        rig.client.post(
            "/api/v1beta/events/batch",
            json={"events": [rig.rest_event(event_type)]},
            headers=rig.headers,
        )
    )


OPERATIONS = {
    "publish": Operation(_grpc_publish, _rest_publish),
    "batch publish": Operation(_grpc_batch_publish, _rest_batch_publish),
}


@pytest.fixture(autouse=True)
def broker(mocker, successful_result):
    """Publish every event successfully on both paths."""
    mocker.patch.object(
        publisher, "publish", autospec=True, return_value=successful_result
    )
    mocker.patch.object(
        publisher,
        "batch_publish",
        autospec=True,
        side_effect=lambda events: [successful_result] * len(events),
    )


async def _refusals(rig: SimpleNamespace, operation: Operation, event_type: str):
    """Return whether gRPC and REST, in that order, refused the type."""
    return (
        await operation.grpc(rig, event_type),
        operation.rest(rig, event_type),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", entry_point_params(OPERATIONS))
class TestEventTypeGrammar:
    @pytest.mark.parametrize("event_type", ACCEPTED_TYPES)
    async def test_both_apis_accept_the_type(self, rig, operation, event_type):
        assert await _refusals(rig, operation, event_type) == (False, False)

    @pytest.mark.parametrize("event_type", REFUSED_TYPES)
    async def test_both_apis_refuse_the_type(self, rig, operation, event_type):
        assert await _refusals(rig, operation, event_type) == (True, True)
