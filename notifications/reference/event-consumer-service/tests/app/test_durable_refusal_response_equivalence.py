# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
A durable-queue permission refusal reaches the client exactly as it did when
it was a ``PermissionError``.

The permission gates raise notification_common's ``AuthorizationError``, a
``NotificationBaseException``, where they once raised the builtin
``PermissionError``. The change is meant for telemetry only: as a message-safe
class its message (which names the refused operation and, with per-queue
checks on, the durable queue id) is rendered in the ERROR line, on the span
and in the gRPC access record, where a ``PermissionError`` was named by its
class alone. What the client receives must not move.

Each test here runs the same refusal twice through the real gate
(``_can_or_raise`` against a permission service that answers no): once as the
code raises it, and once with the gate's ``AuthorizationError`` replaced by
``PermissionError``, which is the gate as it was. Both runs go through the
real transport, and every client-visible field is compared:

* gRPC: the status code, the details text and both metadata sets, through a
  gRPC server running notification_common's ``ExceptionInterceptor`` and the
  service's ``EventConsumerServicer``;
* REST: the status, the whole JSON body and every header, through the
  service's FastAPI app and notification_common's error middleware;
* SSE: the whole ``error`` event a stream sends when the refusal is raised
  inside it.

The refusal is also pinned absolutely (403 / PERMISSION_DENIED and the
message), so two equal outcomes cannot come from a broken setup, and the
telemetry difference the change is for is pinned on its own.
"""

import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock

import grpc
import pytest
import pytest_asyncio
from fastapi import Request
from fastapi.testclient import TestClient
from notification_common.errors.error_details import ErrorDetails
from notification_common.errors.errors import AuthorizationError
from notification_common.interceptors import exception_interceptor
from notification_common.interceptors.exception_interceptor import (
    ExceptionInterceptor,
)
from notification_common.permissions import permissions_client
from notification_common.rest.middleware import error_handling_middleware
from nvidia.omniverse.notifications.consumer.v1beta import event_consumer_pb2_grpc
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    DeleteDurableQueueRequest,
)

from app.config import settings
from app.grpc import event_consumer_servicer as servicer_module
from app.grpc.event_consumer_servicer import EventConsumerServicer
from app.lib.auth import authenticate
from app.lib.permissions import permissions
from app.rest.handlers.event_stream_common import event_stream_generator
from app.rest.rest_server import rest_server
from tests.app.rest.routes.rest_calls import request_delete_durable_queue

# The real gate, captured at import: the autouse ``before_each`` fixture
# replaces ``permissions._can_or_raise`` for every test.
_REAL_CAN_OR_RAISE = permissions._can_or_raise

QUEUE_ID = "orders-queue"

# The class the gate raises, and the one it raised before.
REFUSAL = AuthorizationError
FORMER_REFUSAL = PermissionError

# The refusal message for each operation driven below, in each permission mode.
DELETE_REFUSALS = {
    "per-queue": f"Not allowed to delete durable queue '{QUEUE_ID}'",
    "deployment-wide": "Not allowed to delete durable queues",
}
CONSUME_REFUSALS = {
    "per-queue": f"Not allowed to consume from durable queue '{QUEUE_ID}'",
    "deployment-wide": "Not allowed to consume from durable queue",
}

# The stream route the SSE refusal is attributed to.
STREAM_PATH = "/api/v1beta/events/durable/stream"


@pytest.fixture(params=["per-queue", "deployment-wide"])
def permission_mode(request, mocker):
    """Per-queue checks on (the message names the queue) or off."""
    mocker.patch.object(
        settings.settings,
        "per_queue_permissions_enabled",
        request.param == "per-queue",
    )
    return request.param


@pytest.fixture
def refusing_as(mocker, permission_mode):
    """
    Make the real gate refuse, and return a context manager that has it raise
    the given class for the duration of the block.
    """
    mocker.patch.object(permissions, "_can_or_raise", new=_REAL_CAN_OR_RAISE)
    mocker.patch.object(permissions_client, "can", return_value=False)

    @contextmanager
    def _as(refusal_class):
        stand_in = mocker.patch.object(permissions, "AuthorizationError", refusal_class)
        try:
            yield
        finally:
            mocker.stop(stand_in)

    return _as


# --------------------------------------------------------------------------
# gRPC
# --------------------------------------------------------------------------


@pytest_asyncio.fixture
async def grpc_stub(mocker):
    """
    A client of a gRPC server that runs the service's servicer behind
    notification_common's ExceptionInterceptor, which turns a raised
    exception into the status the client receives.
    """
    mocker.patch.object(servicer_module, "authenticate", new=AsyncMock())
    server = grpc.aio.server(interceptors=[ExceptionInterceptor()])
    event_consumer_pb2_grpc.add_EventConsumerServiceServicer_to_server(
        EventConsumerServicer(), server
    )
    port = server.add_insecure_port("localhost:0")
    await server.start()
    try:
        async with grpc.aio.insecure_channel(f"localhost:{port}") as channel:
            yield event_consumer_pb2_grpc.EventConsumerServiceStub(channel)
    finally:
        await server.stop(None)


async def _grpc_refusal(stub) -> dict:
    """Every client-visible field of a refused DeleteDurableQueue."""
    with pytest.raises(grpc.aio.AioRpcError) as raised:
        await stub.DeleteDurableQueue(DeleteDurableQueueRequest(queue_id=QUEUE_ID))
    error = raised.value
    return {
        "code": error.code(),
        "details": error.details(),
        "initial_metadata": tuple(error.initial_metadata() or ()),
        "trailing_metadata": tuple(error.trailing_metadata() or ()),
    }


@pytest.mark.asyncio
class TestGrpcRefusalIsUnchanged:
    async def test_the_client_receives_what_a_permission_error_gave(
        self, grpc_stub, refusing_as
    ):
        with refusing_as(FORMER_REFUSAL):
            former = await _grpc_refusal(grpc_stub)
        with refusing_as(REFUSAL):
            current = await _grpc_refusal(grpc_stub)

        assert current == former

    async def test_the_refusal_is_permission_denied_with_the_message(
        self, grpc_stub, refusing_as, permission_mode
    ):
        with refusing_as(REFUSAL):
            refusal = await _grpc_refusal(grpc_stub)

        assert (refusal["code"], refusal["details"]) == (
            grpc.StatusCode.PERMISSION_DENIED,
            DELETE_REFUSALS[permission_mode],
        )


# --------------------------------------------------------------------------
# REST
# --------------------------------------------------------------------------


@pytest.fixture
def rest_client():
    """
    A client of the service's FastAPI app, with the token check passed so the
    request reaches the permission gate.
    """

    async def _authenticated():
        return None

    rest_server.dependency_overrides[authenticate] = _authenticated
    yield TestClient(rest_server)
    rest_server.dependency_overrides.pop(authenticate, None)


def _rest_refusal(client) -> dict:
    """Every client-visible field of a refused DELETE /queues/durable."""
    response = request_delete_durable_queue(client, QUEUE_ID)
    return {
        "status": response.status_code,
        "body": response.json(),
        "headers": dict(response.headers),
    }


class TestRestRefusalIsUnchanged:
    def test_the_client_receives_what_a_permission_error_gave(
        self, rest_client, refusing_as
    ):
        with refusing_as(FORMER_REFUSAL):
            former = _rest_refusal(rest_client)
        with refusing_as(REFUSAL):
            current = _rest_refusal(rest_client)

        assert current == former

    def test_the_refusal_is_403_with_the_message(
        self, rest_client, refusing_as, permission_mode
    ):
        with refusing_as(REFUSAL):
            refusal = _rest_refusal(rest_client)

        assert (refusal["status"], refusal["body"]) == (
            403,
            {"detail": DELETE_REFUSALS[permission_mode]},
        )


# --------------------------------------------------------------------------
# SSE
# --------------------------------------------------------------------------


async def _sse_refusal(connection_metadata) -> dict:
    """The ``error`` event a durable stream sends when its gate refuses."""

    async def _refused_source():
        await permissions.raise_if_cant_consume_durable(QUEUE_ID)
        yield  # pragma: no cover - the gate raises first

    request = MagicMock(spec=Request)
    request.method = "GET"
    request.url = MagicMock(path=STREAM_PATH)
    request.is_disconnected = AsyncMock(return_value=False)

    events = [
        event
        async for event in event_stream_generator(
            request=request,
            event_source=_refused_source(),
            queue_id=QUEUE_ID,
            connection_metadata=connection_metadata,
        )
    ]
    return events[-1]


@pytest.mark.asyncio
class TestSseRefusalIsUnchanged:
    async def test_the_error_event_is_what_a_permission_error_gave(
        self, refusing_as, connection_metadata
    ):
        with refusing_as(FORMER_REFUSAL):
            former = await _sse_refusal(connection_metadata)
        with refusing_as(REFUSAL):
            current = await _sse_refusal(connection_metadata)

        assert current == former

    async def test_the_error_event_carries_403_and_the_message(
        self, refusing_as, connection_metadata, permission_mode
    ):
        with refusing_as(REFUSAL):
            event = await _sse_refusal(connection_metadata)

        assert (event["event"], json.loads(event["data"])) == (
            "error",
            {
                "message": CONSUME_REFUSALS[permission_mode],
                "status_code": 403,
                "grpc_code": [7, "permission denied"],
            },
        )


# --------------------------------------------------------------------------
# Telemetry, which the change is for
# --------------------------------------------------------------------------


async def _gate_refusal() -> Exception:
    """The exception the real delete gate raises when it refuses."""
    with pytest.raises(Exception) as raised:
        await permissions.raise_if_cant_delete_durable_queue(QUEUE_ID)
    return raised.value


class TestRefusalTelemetry:
    """
    Telemetry carries the refusal's message, where a ``PermissionError`` was
    named by its class alone; with per-queue checks on, that message names the
    queue.
    """

    @pytest.mark.asyncio
    async def test_the_access_record_message_is_the_refusal_message(
        self, refusing_as, permission_mode
    ):
        with refusing_as(REFUSAL):
            refusal = await _gate_refusal()

        assert ErrorDetails(refusal).telemetry_message == (
            DELETE_REFUSALS[permission_mode]
        )

    @pytest.mark.asyncio
    async def test_a_permission_error_gave_the_access_record_its_class_only(
        self, refusing_as
    ):
        with refusing_as(FORMER_REFUSAL):
            refusal = await _gate_refusal()

        assert ErrorDetails(refusal).telemetry_message == "PermissionError"

    @pytest.mark.asyncio
    async def test_the_grpc_error_line_carries_the_refusal_message(
        self, grpc_stub, refusing_as, permission_mode, caplog
    ):
        with refusing_as(REFUSAL):
            await _grpc_refusal(grpc_stub)

        lines = [
            r.getMessage()
            for r in caplog.records
            if r.name == exception_interceptor.logger.name
        ]
        assert [line.split(": ", 1)[1] for line in lines] == [
            f"AuthorizationError: {DELETE_REFUSALS[permission_mode]}"
        ]

    @pytest.mark.asyncio
    async def test_the_two_runs_raise_the_two_classes(
        self, grpc_stub, refusing_as, permission_mode, caplog
    ):
        # Shows the comparisons above compare a PermissionError run with an
        # AuthorizationError run, in that order, and not one class twice.
        with refusing_as(FORMER_REFUSAL):
            await _grpc_refusal(grpc_stub)
        with refusing_as(REFUSAL):
            await _grpc_refusal(grpc_stub)

        lines = [
            r.getMessage()
            for r in caplog.records
            if r.name == exception_interceptor.logger.name
        ]
        assert [line.split(": ", 1)[1] for line in lines] == [
            "PermissionError",
            f"AuthorizationError: {DELETE_REFUSALS[permission_mode]}",
        ]

    def test_the_rest_error_line_carries_the_refusal_message(
        self, rest_client, refusing_as, permission_mode, caplog
    ):
        with refusing_as(REFUSAL):
            _rest_refusal(rest_client)

        lines = [
            r.getMessage()
            for r in caplog.records
            if r.name == error_handling_middleware.logger.name
        ]
        assert [line.split(": ", 1)[1] for line in lines] == [
            f"AuthorizationError: {DELETE_REFUSALS[permission_mode]}"
        ]
