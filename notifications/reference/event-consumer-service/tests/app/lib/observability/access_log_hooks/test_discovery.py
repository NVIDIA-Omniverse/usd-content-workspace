# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Discovery, health and reflection calls write no access record on the
service's gRPC server, whether the server serves the method or not.

The served calls run against the real health, reflection and v2alpha
capabilities servicers, registered the way the library's server registers
them. The unserved ones cover every version a client may probe: the
platform's discovery scan probes the v2beta capabilities method before the
v2alpha one this server serves, and reflection clients probe v1 before the
served v1alpha. A method the server does not know still writes one record.
"""

import asyncio

import grpc
import pytest
import pytest_asyncio
from grpc_health.v1 import health_pb2, health_pb2_grpc
from grpc_reflection.v1alpha import reflection_pb2, reflection_pb2_grpc
from notification_common.config.common_settings import common_settings
from notification_common.interceptors import interceptors as interceptors_module

from app.grpc.grpc_server import GrpcServer
from nvidia.omniverse.discovery.capabilities.v2alpha import (
    capabilities_service_pb2,
    capabilities_service_pb2_grpc,
)

#: The infrastructure and discovery method paths a client may call, sent to
#: a server that serves none of them.
DISCOVERY_METHODS = [
    "/nvidia.omniverse.discovery.capabilities.v2alpha.CapabilitiesService/"
    "ListServices",
    "/nvidia.omniverse.discovery.capabilities.v2beta.CapabilitiesService/"
    "ListServices",
    "/grpc.health.v1.Health/Check",
    "/grpc.health.v1.Health/Watch",
    "/grpc.reflection.v1.ServerReflection/ServerReflectionInfo",
    "/grpc.reflection.v1alpha.ServerReflection/ServerReflectionInfo",
]

#: A method no server serves, outside every excluded package.
UNKNOWN_METHOD = "/nvidia.omniverse.unknown.v1.UnknownService/Probe"

#: Bounds each served call; each returns within a few loop passes, so this
#: only turns a hang into a failure.
HANG_GUARD_S = 30.0


async def _call_unserved(channel: grpc.aio.Channel, method: str) -> None:
    """Call ``method`` with an empty request; the server answers UNIMPLEMENTED."""
    with pytest.raises(grpc.aio.AioRpcError):
        await channel.unary_unary(method)(b"")


@pytest.mark.asyncio
class TestUnservedDiscoveryCallsWriteNoRecord:
    """Each discovery, health or reflection probe the server does not serve."""

    @pytest.mark.parametrize("method", DISCOVERY_METHODS)
    async def test_writes_no_record(self, grpc_channel, access_records, method):
        await _call_unserved(grpc_channel, method)

        assert access_records.accesses == []

    async def test_an_unknown_method_writes_one_record(
        self, grpc_channel, access_records
    ):
        # Guards the check above: an unserved method outside the excluded
        # packages is recorded, by the time its call returns.
        await _call_unserved(grpc_channel, UNKNOWN_METHOD)

        assert len(access_records.accesses) == 1


@pytest_asyncio.fixture
async def discovery_channel(access_records, mocker):
    """
    A channel to an in-process server that carries the service's servicer
    and the library's health, reflection and capabilities servicers, behind
    the library's interceptors built with the service's hooks.

    The discovery servicers are registered through the library server's own
    steps, which ``GrpcServer`` inherits, so they are wired as in
    production; each step serves its servicer only while its switch is on.
    """
    mocker.patch.object(common_settings, "tracing_enabled", False)
    mocker.patch.object(common_settings, "metrics_enabled", False)
    mocker.patch.object(common_settings, "grpc_health_checking_enabled", True)
    mocker.patch.object(common_settings, "grpc_reflection_enabled", True)
    mocker.patch.object(common_settings, "grpc_capabilities_enabled", True)
    auth_settings = mocker.Mock()
    auth_settings.authentication_enabled.return_value = False
    mocker.patch.object(interceptors_module, "auth_settings", auth_settings)

    server = grpc.aio.server(
        interceptors=await interceptors_module.get_interceptors(
            access_log_hooks=GrpcServer.access_log_hooks()
        )
    )
    GrpcServer.add_servicers(server)
    GrpcServer._configure_capabilities(server)
    await GrpcServer._configure_health(server)
    GrpcServer._configure_reflection(server)
    port = server.add_insecure_port("localhost:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"localhost:{port}")

    yield channel

    await channel.close()
    await server.stop(None)


async def _health_check(channel):
    stub = health_pb2_grpc.HealthStub(channel)
    await stub.Check(health_pb2.HealthCheckRequest(service="liveness"))


async def _health_watch(channel):
    # A Watch streams until the client leaves: read the first status, then
    # cancel the call so nothing is left running.
    call = health_pb2_grpc.HealthStub(channel).Watch(
        health_pb2.HealthCheckRequest(service="liveness")
    )
    try:
        await call.read()
    finally:
        call.cancel()


async def _reflection_info(channel):
    stub = reflection_pb2_grpc.ServerReflectionStub(channel)

    async def _one_request():
        yield reflection_pb2.ServerReflectionRequest(list_services="")

    [_ async for _ in stub.ServerReflectionInfo(_one_request())]


async def _list_services(channel):
    stub = capabilities_service_pb2_grpc.CapabilitiesServiceStub(channel)
    await stub.ListServices(capabilities_service_pb2.ListServicesRequest())


#: Each served discovery call, by the method it calls.
SERVED_CALLS = {
    "health-check": _health_check,
    "health-watch": _health_watch,
    "reflection-v1alpha": _reflection_info,
    "capabilities-v2alpha": _list_services,
}


@pytest.mark.asyncio
class TestServedDiscoveryCallsWriteNoRecord:
    """Each served discovery, health or reflection call succeeds, unrecorded."""

    @pytest.mark.parametrize("call", list(SERVED_CALLS))
    async def test_writes_no_record(self, discovery_channel, access_records, call):
        # A call the server did not serve would raise UNIMPLEMENTED here, so
        # the check below runs only on a served call.
        await asyncio.wait_for(SERVED_CALLS[call](discovery_channel), HANG_GUARD_S)

        assert access_records.accesses == []

    async def test_an_unknown_method_writes_one_record(
        self, discovery_channel, access_records
    ):
        # Guards the check above against a capture that sees nothing on this
        # server.
        await _call_unserved(discovery_channel, UNKNOWN_METHOD)

        assert len(access_records.accesses) == 1
