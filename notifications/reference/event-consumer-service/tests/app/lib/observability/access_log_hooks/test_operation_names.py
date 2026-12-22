# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The operation names the service's access records report, and the published
set the operation filter accepts.

A REST route and the gRPC method that serve the same request report the same
name, and ``PUBLISHED_OPERATIONS`` is exactly the set of names any method or
logged route reports: a new RPC or route without a published name, or a stale
published name, fails here. A REST route reports the ``operation_id`` it
declares, which is also its OpenAPI operationId, so the access records and the
OpenAPI document name each operation the same way.
"""

import pytest
from fastapi.routing import APIRoute, iter_route_contexts
from notification_common.access_log.hooks import (
    grpc_default_operation_name,
    reported_operation_name,
    rest_default_operation_name,
)
from notification_common.config.observability_config import ACCESS_LOG_EXCLUDED_PATHS

from app.lib.observability.access_log_hooks import (
    ACCESS_LOG_HOOKS,
    PUBLISHED_OPERATIONS,
)
from app.rest.rest_server import rest_server
from nvidia.omniverse.notifications.consumer.v1beta import event_consumer_pb2
from tests.app.lib.observability.access_log_hooks.calls import (
    GRPC_OPERATIONS,
    GRPC_RECORD_COUNTS,
    REST_OPERATIONS,
    V1,
    V1BETA,
)

_SERVICE = event_consumer_pb2.DESCRIPTOR.services_by_name["EventConsumerService"]

#: The name each EventConsumerService method reports, by its method path.
GRPC_REPORTED_NAMES = {
    f"/{_SERVICE.full_name}/{method.name}": reported_operation_name(
        grpc_default_operation_name(f"/{_SERVICE.full_name}/{method.name}"),
        ACCESS_LOG_HOOKS,
    )
    for method in _SERVICE.methods
}

#: The paths that write no record: the library's and the service's own.
_EXCLUDED_PATHS = frozenset(ACCESS_LOG_EXCLUDED_PATHS) | frozenset(
    ACCESS_LOG_HOOKS.excluded_paths
)

#: Every API route, logged or not, by method and path, under both prefixes the
#: router is mounted under. FastAPI's own docs routes are not API routes.
API_ROUTES = {
    f"{'|'.join(sorted(route.methods))} {route.path}": route
    for route in iter_route_contexts(rest_server.routes)
    if isinstance(route.original_route, APIRoute)
}

#: The name each logged REST route reports, by method and path, under both
#: prefixes the router is mounted under.
REST_REPORTED_NAMES = {
    f"{'|'.join(sorted(route.methods))} {route.path}": reported_operation_name(
        rest_default_operation_name(route), ACCESS_LOG_HOOKS
    )
    for route in iter_route_contexts(rest_server.routes)
    if route.path.startswith((f"{V1}/", f"{V1BETA}/"))
    and route.path not in _EXCLUDED_PATHS
}


class TestRestOperationNames:
    """Each REST route reports the operation name its gRPC method reports."""

    @pytest.mark.parametrize("operation", list(REST_OPERATIONS))
    @pytest.mark.parametrize("prefix", [V1BETA, V1])
    def test_every_record_names_the_operation(self, rest_records, operation, prefix):
        records = rest_records(REST_OPERATIONS[operation], prefix=prefix)

        assert {r.get("operation") for r in records} == {operation}


@pytest.mark.asyncio
class TestGrpcOperationNames:
    """Each gRPC method reports the operation name its REST route reports."""

    @pytest.mark.parametrize("operation", list(GRPC_OPERATIONS))
    async def test_every_record_names_the_operation(
        self, grpc_stub, access_records, operation
    ):
        await GRPC_OPERATIONS[operation](grpc_stub)
        records = await access_records.wait_for(GRPC_RECORD_COUNTS[operation])

        assert {r.get("operation") for r in records} == {operation}

    async def test_a_dead_letter_session_names_its_operation(
        self, dead_letter_session, access_records
    ):
        await dead_letter_session.run(
            event_consumer_pb2.ManageDeadLetteredEventsRequest()
        )
        records = await access_records.wait_for(2)

        assert {r.get("operation") for r in records} == {"manage_dead_lettered_events"}


class TestPublishedOperations:
    """``PUBLISHED_OPERATIONS`` is exactly the names the service reports."""

    @pytest.mark.parametrize("method", list(GRPC_REPORTED_NAMES))
    def test_every_grpc_method_reports_a_published_name(self, method):
        assert GRPC_REPORTED_NAMES[method] in PUBLISHED_OPERATIONS

    @pytest.mark.parametrize("route", list(REST_REPORTED_NAMES))
    def test_every_logged_route_reports_a_published_name(self, route):
        assert REST_REPORTED_NAMES[route] in PUBLISHED_OPERATIONS

    @pytest.mark.parametrize("operation", sorted(PUBLISHED_OPERATIONS))
    def test_every_published_name_is_reported(self, operation):
        reported = set(GRPC_REPORTED_NAMES.values()) | set(REST_REPORTED_NAMES.values())

        assert operation in reported

    def test_the_hooks_publish_the_set(self):
        assert ACCESS_LOG_HOOKS.published_operations == PUBLISHED_OPERATIONS

    def test_both_prefixes_have_logged_routes(self):
        # Guards the route checks above against a walk that finds nothing.
        prefixes = {route.split(" ")[1].split("/")[2] for route in REST_REPORTED_NAMES}

        assert prefixes == {"v1", "v1beta"}

    def test_the_health_and_metrics_routes_are_not_operations(self):
        assert not {"health_check", "channel_pool_metrics"} & PUBLISHED_OPERATIONS


class TestRestOperationIds:
    """
    Each REST route declares its ``operation_id``, and a logged route reports
    exactly that as its operation name.

    A route without one falls back to its function's name in the records and
    to FastAPI's generated id in the OpenAPI document, which then disagree.
    """

    @pytest.mark.parametrize("route", list(API_ROUTES))
    def test_every_route_declares_an_operation_id(self, route):
        operation_id = API_ROUTES[route].operation_id

        assert isinstance(operation_id, str) and operation_id

    @pytest.mark.parametrize("route", list(REST_REPORTED_NAMES))
    def test_every_logged_route_reports_its_operation_id(self, route):
        assert REST_REPORTED_NAMES[route] == API_ROUTES[route].operation_id

    def test_the_hooks_rename_nothing(self):
        # A rename would make the record's name differ from the operationId,
        # and the library does not flag a key no route or method reports.
        assert dict(ACCESS_LOG_HOOKS.operation_names) == {}

    def test_both_prefixes_have_api_routes(self):
        # Guards the route checks above against a walk that finds nothing.
        prefixes = {route.split(" ")[1].split("/")[2] for route in API_ROUTES}

        assert prefixes == {"v1", "v1beta"}
