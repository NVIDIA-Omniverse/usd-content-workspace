# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The operation filter on the REST adapter: a dropped request writes no record.

Each scenario is run once with its operation dropped, by the exclude list and
by an include list that leaves it out, and once with it kept. A control request
to ``INSIDE_PATH`` (operation ``get_inside``, which no scenario uses) follows
each dropped request: its record shows that the app was logging.
"""

from collections.abc import Callable
from typing import Any, NamedTuple

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from notification_common.access_log import AccessLogHooks, headers, record_rejection
from notification_common.auth.principal_source import PrincipalSource
from tests.conftest import HEADERS_LOGGER
from tests.rest.conftest import (
    PAYLOAD_TOO_LARGE,
    RESOURCE_PATH,
    AnswerPayloadTooLarge,
)
from tests.rest.middleware.access_log_middleware.conftest import (
    BATCH_PATH,
    FEED_PATH,
    INSIDE_PATH,
    INSIDE_SYNC_PATH,
    JSON_HEADERS,
    TOO_LARGE_MESSAGE,
    UNPROCESSABLE_PATH,
    _batch_body,
    _http_scope,
    _ReceiveProbe,
    _rest_record,
)

#: The operation of the control request.
CONTROL_OPERATION = "get_inside"


def _raise_http_exception():
    raise HTTPException(status_code=400, detail="bad input")


class Scenario(NamedTuple):
    """A request of one operation, and the records it writes when kept."""

    operation: str
    run: Callable[[Any], Any]
    kept_records: int
    app_kwargs: dict = {}
    batch: bool = False
    rejecting_layer: bool = False


def _client(app):
    return TestClient(app, raise_server_exceptions=False, headers=JSON_HEADERS)


def _inside_raising(app):
    app.inside.action = _raise_http_exception
    _client(app).get(INSIDE_SYNC_PATH)


SCENARIOS = {
    "ok": Scenario("get_item", lambda app: _client(app).get("/api/v1/items/7"), 1),
    "pre-routing-401": Scenario(
        "get_resource",
        lambda app: _client(app).get(RESOURCE_PATH),
        1,
        app_kwargs={"principal_source": PrincipalSource.JWT},
    ),
    "record-rejection-in-the-stack": Scenario(
        "get_resource",
        lambda app: _client(app).get(RESOURCE_PATH),
        1,
        rejecting_layer=True,
    ),
    "record-rejection-outside-the-stack": Scenario(
        "get_resource",
        lambda app: record_rejection(_http_scope(app), PAYLOAD_TOO_LARGE),
        1,
    ),
    "validation-422": Scenario(
        "get_item", lambda app: _client(app).get("/api/v1/items/not-a-number"), 1
    ),
    "handler-error": Scenario(
        "get_unprocessable", lambda app: _client(app).get(UNPROCESSABLE_PATH), 1
    ),
    "http-exception": Scenario("get_inside_sync", _inside_raising, 1),
    "unwound-items": Scenario(
        "batch_publish",
        lambda app: _client(app).post(BATCH_PATH, content=_batch_body(2)),
        2,
        batch=True,
    ),
    "event-stream": Scenario(
        "get_feed", lambda app: _client(app).get(f"{FEED_PATH}?topic=t"), 2
    ),
}

#: The two ways a list can drop a scenario's operation, by the filter lists.
DROPPING_FILTERS = {
    "exclude": lambda operation: {"exclude": [operation]},
    "include": lambda _operation: {"include": [CONTROL_OPERATION]},
}


@pytest.fixture
def scenario_app(access_app, batch_hooks):
    """Return a callable that builds a scenario's app."""

    def _build(scenario):
        app = access_app(batch_hooks if scenario.batch else None, **scenario.app_kwargs)
        if scenario.rejecting_layer:
            app.add_middleware(
                AnswerPayloadTooLarge, message=TOO_LARGE_MESSAGE, record=True
            )
        return app

    return _build


class TestAccessLogMiddleware:
    class TestCall:
        class TestOperationFilter:
            @pytest.mark.parametrize(
                "lists", DROPPING_FILTERS.values(), ids=list(DROPPING_FILTERS)
            )
            @pytest.mark.parametrize(
                "scenario", SCENARIOS.values(), ids=list(SCENARIOS)
            )
            def test_dropped_request_writes_no_record(
                self, scenario_app, operation_filter, access_records, scenario, lists
            ):
                app = scenario_app(scenario)
                operation_filter(**lists(scenario.operation))

                scenario.run(app)
                _client(app).get(INSIDE_PATH)

                assert [record["endpoint"] for record in access_records.records()] == [
                    f"GET {INSIDE_PATH}"
                ]

            @pytest.mark.parametrize(
                "scenario", SCENARIOS.values(), ids=list(SCENARIOS)
            )
            def test_kept_request_writes_its_records(
                self, scenario_app, operation_filter, access_records, scenario
            ):
                app = scenario_app(scenario)
                operation_filter(include=[scenario.operation])

                scenario.run(app)

                assert [record["operation"] for record in access_records.records()] == [
                    scenario.operation
                ] * scenario.kept_records

            def test_dropped_request_is_answered_by_its_handler(
                self, client, operation_filter
            ):
                operation_filter(exclude=["get_item"])

                assert client.get("/api/v1/items/7").json() == {"item_id": 7}

            @pytest.mark.parametrize(
                "lists",
                [{"exclude": ["get_item"]}, {"include": ["get_item"]}],
                ids=["exclude", "include"],
            )
            def test_unknown_route_is_still_recorded(
                self, client, operation_filter, access_records, lists
            ):
                operation_filter(**lists)

                client.get("/api/v1/nothing/here")

                assert access_records.records() == [
                    _rest_record("GET /api/v1/nothing/here", response={"status": 404})
                ]

            def test_reported_name_is_matched_not_the_default(
                self, access_app, operation_filter, access_records
            ):
                client = TestClient(
                    access_app(AccessLogHooks(operation_names={"get_item": "item"}))
                )
                operation_filter(exclude=["item"])

                client.get("/api/v1/items/7")
                client.get(INSIDE_PATH)

                assert [record["operation"] for record in access_records.records()] == [
                    CONTROL_OPERATION
                ]

        class TestDroppedBody:
            """A dropped request's body is never copied nor extracted."""

            @pytest.fixture
            def dropped_batch(
                self, access_app, batch_hooks, make_asgi, operation_filter
            ):
                """An ``AsgiHarness`` whose batch app drops ``batch_publish``."""
                operation_filter(exclude=["batch_publish"])
                seen = []
                app = access_app(batch_hooks)
                app.add_middleware(_ReceiveProbe, seen=seen)
                harness = make_asgi(app)
                harness.body = _batch_body(2)
                harness.seen = seen
                return harness

            @pytest.mark.asyncio
            async def test_app_gets_the_server_receive(self, dropped_batch):
                await dropped_batch.start(BATCH_PATH, "POST")

                assert dropped_batch.seen == [dropped_batch.server_receive]

            @pytest.mark.asyncio
            async def test_extractor_is_never_called(
                self, dropped_batch, batch_extractor
            ):
                await dropped_batch.start(BATCH_PATH, "POST")

                assert (dropped_batch.sent[0]["status"], batch_extractor.called) == (
                    200,
                    False,
                )

        class TestOverLengthHeader:
            """
            A dropped request never measures its mapped headers, so an
            over-length one is never reported; a kept one is, once.
            """

            @pytest.fixture
            def long_header_request(
                self, access_app, access_log_headers, operation_filter
            ):
                """
                Return a callable: one request carrying an over-length mapped
                header, with ``get_resource`` dropped or kept.
                """
                access_log_headers({"big": "x-big", "rid": "x-request-id"})
                client = TestClient(access_app())

                def _request(dropped):
                    operation_filter(exclude=["get_resource"] if dropped else [])
                    client.get(
                        RESOURCE_PATH,
                        headers={"x-big": "a" * 1025, "x-request-id": "r-1"},
                    )

                return _request

            def test_dropped_request_reports_nothing(
                self, long_header_request, logger_warnings
            ):
                long_header_request(dropped=True)

                assert (
                    logger_warnings(HEADERS_LOGGER),
                    headers._omitted_for_length,
                ) == ([], set())

            def test_kept_request_records_the_other_headers_and_reports_it(
                self, long_header_request, logger_warnings, access_records
            ):
                long_header_request(dropped=False)

                assert (
                    access_records.record().get("big"),
                    access_records.record()["rid"],
                    len(logger_warnings(HEADERS_LOGGER)),
                    headers._omitted_for_length,
                ) == (None, "r-1", 1, {"x-big"})
