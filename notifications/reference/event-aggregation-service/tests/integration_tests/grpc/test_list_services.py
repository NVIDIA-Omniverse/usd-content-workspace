# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import grpc
import pytest
import pytest_asyncio
from grpc.aio import AioRpcError, insecure_channel

from app.main import GrpcServer
from tests.conftest import listen

from nvidia.omniverse.discovery.capabilities.v2alpha import (
    capabilities_service_pb2,
    capabilities_service_pb2_grpc,
)
from nvidia.omniverse.notifications.publisher.v1beta import (
    event_publisher_pb2,
    event_publisher_pb2_grpc,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def capabilities_server():
    """Serve the production server assembly; yield the address to dial."""
    # Build the real production server assembly (application servicer, auth
    # interceptor stack, and the Discovery CapabilitiesService) so the auth
    # exemption is exercised end to end. `_make_server` binds the port it is
    # given but does not return the port the kernel picked, so the test adds a
    # second listener whose address it knows and dials only that one. The
    # server keeps the options `_make_server` builds, which have no way to turn
    # off gRPC's SO_REUSEPORT: unlike the `serving` servers in the top-level
    # conftest, a later bind to this port by number could still join it. The
    # kernel never hands out a port already held on 127.0.0.1, and the rows
    # here assert on responses only, so that residual is accepted.
    server = await GrpcServer._make_server("127.0.0.1:0")
    address = listen(server)
    await server.start()
    yield address
    await server.stop(None)


@pytest_asyncio.fixture
async def capabilities_stub(capabilities_server):
    async with insecure_channel(capabilities_server) as c:
        yield capabilities_service_pb2_grpc.CapabilitiesServiceStub(c)


@pytest_asyncio.fixture
async def event_publishing_stub(capabilities_server):
    # A stub for the non-exempt EventPublishingService on the same production
    # server assembly, used to prove the AuthInterceptor is actually enforcing
    # auth (so the ListServices exemption cannot pass for the wrong reason).
    async with insecure_channel(capabilities_server) as c:
        yield event_publisher_pb2_grpc.EventPublishingServiceStub(c)


class TestPublishEvent:
    async def test_rejects_call_without_auth_metadata(self, event_publishing_stub):
        # Negative control: a non-exempt RPC with no authorization metadata must
        # be rejected by the AuthInterceptor with UNAUTHENTICATED.
        with pytest.raises(AioRpcError) as exc_info:
            await event_publishing_stub.PublishEvent(
                event_publisher_pb2.PublishEventRequest()
            )
        assert exc_info.value.code() == grpc.StatusCode.UNAUTHENTICATED


class TestListServices:
    async def test_succeeds_without_auth_metadata(self, capabilities_stub):
        # No authorization metadata is supplied; the RPC completing at all
        # proves the ListServices auth exemption works end to end.
        response = await capabilities_stub.ListServices(
            capabilities_service_pb2.ListServicesRequest()
        )
        assert len(response.services) == 1

    async def test_advertises_notification_aggregation_without_auth_metadata(
        self, capabilities_stub
    ):
        response = await capabilities_stub.ListServices(
            capabilities_service_pb2.ListServicesRequest()
        )
        assert response.services[0].service_name == "notification-aggregation"
