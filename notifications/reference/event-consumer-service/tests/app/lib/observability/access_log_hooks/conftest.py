# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The record capture, the REST client and the in-process gRPC server that two
or more of this package's modules use.

The REST client drives the real app; the gRPC server carries the real
servicer behind the library's interceptors, built with the hooks the
service's gRPC server returns. The broker-touching work is stubbed on both.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import grpc
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from notification_common.access_log import records as access_records_module
from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import ChannelNotAvailableError
from notification_common.interceptors import interceptors as interceptors_module
from sse_starlette import sse

from app.grpc import dead_lettered_events_rpc
from app.grpc import event_consumer_servicer as servicer_module
from app.grpc import non_durable_events_rpc
from app.grpc.grpc_server import GrpcServer
from app.lib.permissions import permissions
from app.lib.rabbitmq import (
    DurableQueueConsumer,
    NonDurableQueueConsumer,
    capacity_guard,
)
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter_actions import ReplayResult, ReplayStatus
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from app.rest import event_stream_routes
from app.rest.rest_server import rest_server
from nvidia.omniverse.notifications.consumer.v1beta import event_consumer_pb2_grpc
from tests.app.lib.observability.access_log_hooks.calls import (
    QUEUE_ID,
    SENTINEL_PRINCIPAL,
    RecordStream,
    requests_of,
    settle,
)


@pytest.fixture
def mock_principal():
    """Every request resolves to the sentinel principal (see tests/conftest)."""
    return SENTINEL_PRINCIPAL


@pytest.fixture
def access_records(mocker):
    """
    Turn access records on and capture them.

    The library's writer looks up ``sys.stdout`` on each write through its
    module's ``sys`` name, which is replaced for the test; replacing
    ``sys.stdout`` itself would not hold against pytest's own capture.
    """
    stream = RecordStream()
    mocker.patch.object(common_settings, "access_log_enabled", True)
    mocker.patch.object(access_records_module, "sys", SimpleNamespace(stdout=stream))
    return stream


@pytest.fixture
def admitted(mocker):
    """Admit every stream: the capacity guards answer for the broker."""
    mocker.patch.object(capacity_guard, "raise_if_at_capacity")


# --------------------------------------------------------------------------
# REST
# --------------------------------------------------------------------------


@pytest.fixture
def rest_client(access_records, admitted, mocker):
    """
    A test client over the real app, with every route body stubbed so a
    request reaches a real response without a broker.
    """

    async def _empty_stream(*_args, **_kwargs):
        async def _no_events():
            return
            yield  # pragma: no cover

        return sse.EventSourceResponse(_no_events())

    mocker.patch.object(
        event_stream_routes, "non_durable_events_stream", side_effect=_empty_stream
    )
    mocker.patch.object(
        event_stream_routes, "durable_events_stream", side_effect=_empty_stream
    )
    mocker.patch.object(
        DurableQueueConsumer, "create_queue", return_value=(QUEUE_ID, True)
    )
    mocker.patch.object(DurableQueueConsumer, "delete_queue")
    mocker.patch.object(DurableQueueConsumer, "update_queue")
    return TestClient(rest_server, raise_server_exceptions=False)


@pytest.fixture
def rest_records(rest_client, access_records):
    """Make one REST request and return the records it wrote."""

    def _run(request, **kwargs) -> list[dict]:
        response = request(rest_client, **kwargs)
        assert response.status_code < 300, response.text
        return access_records.accesses

    return _run


# --------------------------------------------------------------------------
# gRPC
# --------------------------------------------------------------------------


@pytest_asyncio.fixture
async def grpc_channel(access_records, admitted, mocker):
    """
    A channel to an in-process server that carries the service's servicer
    and the library's interceptors, built with the hooks the service's gRPC
    server returns. The broker-touching work is stubbed; a non-durable
    stream fails at its consumer unless a test installs one.
    """
    mocker.patch.object(common_settings, "tracing_enabled", False)
    mocker.patch.object(common_settings, "metrics_enabled", False)
    # No authentication interceptor: the calls carry no token, and the
    # service's own authentication step is stubbed below.
    auth_settings = mocker.Mock()
    auth_settings.authentication_enabled.return_value = False
    mocker.patch.object(interceptors_module, "auth_settings", auth_settings)
    mocker.patch.object(servicer_module, "authenticate", AsyncMock())
    mocker.patch.object(non_durable_events_rpc, "authenticate", AsyncMock())
    mocker.patch.object(dead_lettered_events_rpc, "authenticate", AsyncMock())

    async def _no_events(*_args, **_kwargs):
        return
        yield  # pragma: no cover

    async def _consume_with_acks(_queue_id):
        return _no_events(), AckTracker()

    mocker.patch.object(DurableQueueConsumer, "consume", side_effect=_no_events)
    mocker.patch.object(
        DurableQueueConsumer, "consume_with_acks", side_effect=_consume_with_acks
    )
    mocker.patch.object(
        DurableQueueConsumer, "_queue_name", AsyncMock(return_value="event-queue:q")
    )
    mocker.patch.object(
        DurableQueueConsumer, "create_queue", return_value=(QUEUE_ID, True)
    )
    mocker.patch.object(DurableQueueConsumer, "delete_queue")
    mocker.patch.object(DurableQueueConsumer, "update_queue")
    mocker.patch.object(
        NonDurableQueueConsumer,
        "get_instance",
        side_effect=ChannelNotAvailableError(),
    )

    server = grpc.aio.server(
        interceptors=await interceptors_module.get_interceptors(
            access_log_hooks=GrpcServer.access_log_hooks()
        )
    )
    GrpcServer.add_servicers(server)
    port = server.add_insecure_port("localhost:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"localhost:{port}")

    yield channel

    await channel.close()
    await server.stop(None)


@pytest.fixture
def grpc_stub(grpc_channel):
    """The service's stub on the in-process server."""
    return event_consumer_pb2_grpc.EventConsumerServiceStub(grpc_channel)


class DeadLetterSession:
    """
    A ``ManageDeadLetteredEvents`` session on the in-process server, over a
    browse that holds the dead letters a test gives it.

    ``hold`` puts a message in the session's tracker under its delivery tag,
    as the browse does when it streams a dead letter. DISCARD and LEAVE run
    for real against the tracker, so a DISCARD evicts its tag; REPLAY is
    stubbed to report the dead letter replayed, settling nothing.
    """

    def __init__(self, stub, mocker):
        self._stub = stub
        self.tracker = AckTracker()
        mocker.patch.object(permissions, "raise_if_cant_inspect_and_replay_all_dlq")
        mocker.patch.object(
            dead_lettered_events_rpc, "warn_if_no_delivery_limit", AsyncMock()
        )

        async def _browse():
            async def _no_dead_letters():
                return
                yield  # pragma: no cover

            return _no_dead_letters(), self.tracker, MagicMock()

        mocker.patch.object(DeadLetterConsumer, "browse", side_effect=_browse)
        mocker.patch.object(
            DeadLetterConsumer,
            "replay",
            return_value=ReplayResult(
                status=ReplayStatus.REPLAYED, origin_queue="origin"
            ),
        )

    def hold(self, message) -> None:
        tag = self.tracker.track(message)
        origin_queue = message.headers["x-death"][0]["queue"]
        self.tracker.describe_dead_letter(tag, origin_queue, replayable=True)

    async def run(self, *requests) -> None:
        """Send ``requests``, half-close, and finish the session."""
        await settle(self._stub.ManageDeadLetteredEvents(requests_of(*requests)))


@pytest.fixture
def dead_letter_session(grpc_stub, mocker):
    return DeadLetterSession(grpc_stub, mocker)
