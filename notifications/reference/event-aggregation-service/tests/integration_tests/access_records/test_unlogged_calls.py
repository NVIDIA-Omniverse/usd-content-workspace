# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The infrastructure and discovery calls, which write no access record.

The REST health, docs and OpenAPI paths, and the gRPC discovery calls of every
version, are in notification-common's exclusions, and the service adds none of
its own. The discovery rows run against the production server assembly
(`GrpcServer._make_server`), as tests/integration_tests/grpc/
test_list_services.py does, so they cover the capabilities service the service
actually serves. Each kind of call has a positive control: a call that matches
no operation still writes one record.
"""

import pytest
import pytest_asyncio
from grpc.aio import AioRpcError, insecure_channel
from notification_common.config.common_settings import common_settings
from notification_common.interceptors import interceptors

from app.main import GrpcServer
from tests.conftest import listen
from tests.integration_tests.access_records.conftest import (
    BATCH_PUBLISH_EVENTS,
    GRPC_SERVICE,
    PUBLISH_EVENT,
)

from nvidia.omniverse.discovery.capabilities.v2alpha import (
    capabilities_service_pb2,
    capabilities_service_pb2_grpc,
)

# The discovery ListServices call of a later version than the service serves,
# which the platform's discovery scan probes first. The service has no v2beta
# stubs, so the call is sent as raw bytes; the served v2alpha call goes through
# its stub.
V2BETA_LIST_SERVICES = (
    "/nvidia.omniverse.discovery.capabilities.v2beta.CapabilitiesService/ListServices"
)

# A method of the publishing service that it does not have: it matches no
# operation, so it writes one record.
UNKNOWN_GRPC_METHOD = f"{GRPC_SERVICE}/NoSuchMethod"

# The REST infrastructure paths the app serves, each answered 200.
INFRASTRUCTURE_PATHS = ["/api/v1beta/health", "/openapi.json", "/docs", "/redoc"]

# The operation filter unset, and each of its lists set: no list changes what
# an excluded call writes.
FILTERS = {
    "no-filter": {},
    "include": {"access_log_include_operations": [PUBLISH_EVENT]},
    "exclude": {"access_log_exclude_operations": [BATCH_PUBLISH_EVENTS]},
}


@pytest.fixture(params=list(FILTERS.values()), ids=list(FILTERS))
def operation_filter(request, mocker):
    """Set the operation filter as the row's param names it."""
    for field, names in request.param.items():
        mocker.patch.object(common_settings, field, names)


@pytest_asyncio.fixture
async def production_server(mocker, access_records, calls_finished):
    """Serve the production server assembly, inside the test's
    `calls_finished` barrier; yield the address to dial.

    The access-records switch is set first, because `get_interceptors` reads
    it when `_make_server` calls it. The barrier is put outermost by wrapping
    that call. As in tests/integration_tests/grpc/test_list_services.py, the
    test adds a listener whose address it knows and dials only that one.
    """
    get_interceptors = interceptors.get_interceptors

    async def _with_barrier(**kwargs):
        return [calls_finished, *await get_interceptors(**kwargs)]

    mocker.patch.object(interceptors, "get_interceptors", _with_barrier)
    server = await GrpcServer._make_server("127.0.0.1:0")
    address = listen(server)
    await server.start()
    yield address
    await server.stop(None)


@pytest_asyncio.fixture
async def channel(production_server):
    async with insecure_channel(production_server) as c:
        yield c


async def _raw_call(channel, method: str, metadata=None) -> None:
    """Send an empty request to a method by its path; a refusal is not under
    test."""
    try:
        await channel.unary_unary(method)(b"", metadata=metadata)
    except AioRpcError:
        pass


@pytest.mark.asyncio
@pytest.mark.usefixtures("operation_filter")
class TestRecordOfADiscoveryCall:
    """A discovery ListServices call writes no record, in the version the
    service serves and in one it does not."""

    async def test_served_version_answers_and_writes_no_record(
        self, channel, access_records_written, calls_finished
    ):
        stub = capabilities_service_pb2_grpc.CapabilitiesServiceStub(channel)
        response = await stub.ListServices(
            capabilities_service_pb2.ListServicesRequest()
        )
        await calls_finished.wait()

        assert (len(response.services), access_records_written()) == (1, [])

    async def test_unserved_version_writes_no_record(
        self, channel, access_records_written, calls_finished
    ):
        await _raw_call(channel, V2BETA_LIST_SERVICES)
        await calls_finished.wait()

        assert access_records_written() == []

    async def test_unknown_method_writes_one_record_without_an_operation(
        self, channel, metadata, access_records_written, calls_finished
    ):
        # The positive control: the same assembly writes the record of a call
        # that matches no operation, so the rows above are not passing on a
        # server that writes no records at all.
        await _raw_call(channel, UNKNOWN_GRPC_METHOD, metadata)
        await calls_finished.wait()

        assert [
            ("operation" in r, r["endpoint"]) for r in access_records_written()
        ] == [(False, UNKNOWN_GRPC_METHOD)]


@pytest.mark.usefixtures("operation_filter")
class TestRecordOfAnInfrastructurePath:
    """A REST health, docs or OpenAPI request writes no record."""

    @pytest.mark.parametrize("path", INFRASTRUCTURE_PATHS)
    def test_writes_no_record(self, client, access_records_written, path):
        # The status shows the path was served, not refused as unrouted.
        response = client.get(path)

        assert (response.status_code, access_records_written()) == (200, [])

    def test_unknown_path_writes_one_record_without_an_operation(
        self, client, access_records_written
    ):
        # The positive control for the rows above.
        client.get("/api/v1beta/no-such-route")

        assert ["operation" in r for r in access_records_written()] == [False]
