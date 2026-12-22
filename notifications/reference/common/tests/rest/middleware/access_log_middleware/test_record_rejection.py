# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from notification_common.access_log import AccessLogHooks, headers, record_rejection
from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import BadRequestError
from notification_common.rest.middleware import access_log_middleware
from notification_common.rest.middleware.access_log_middleware import (
    AccessLogMiddleware,
    record_error_message,
)
from tests.conftest import HEADERS_LOGGER
from tests.rest.conftest import (
    PAYLOAD_TOO_LARGE,
    RESOURCE_PATH,
)
from tests.rest.middleware.access_log_middleware.conftest import (
    CHANNEL_POOL_PATH,
    AsgiHarness,
    _http_scope,
    _rest_record,
)

#: A route whose handler records a rejection, then raises a domain error.
REJECTING_PATH = "/api/v1/rejecting"


class TestRecordRejection:
    @pytest.fixture
    def app(self, access_app):
        return access_app()

    def test_outside_the_layer_writes_the_record_at_once(self, app, access_records):
        record_rejection(_http_scope(app), PAYLOAD_TOO_LARGE)

        assert access_records.records() == [
            _rest_record(
                f"GET {RESOURCE_PATH}",
                operation="get_resource",
                response={"status": PAYLOAD_TOO_LARGE},
            )
        ]

    def test_outside_the_layer_uses_the_app_hooks(self, access_app, access_records):
        app = access_app(AccessLogHooks(operation_names={"get_resource": "res"}))

        record_rejection(_http_scope(app), PAYLOAD_TOO_LARGE)

        assert access_records.record()["operation"] == "res"

    def test_outside_the_layer_without_a_route_has_the_raw_endpoint(
        self, access_log_enabled, access_records
    ):
        record_rejection(_http_scope(None, "/raw"), PAYLOAD_TOO_LARGE)

        assert access_records.records() == [
            _rest_record("GET /raw", response={"status": PAYLOAD_TOO_LARGE})
        ]

    @pytest.mark.parametrize(
        "path, hooks",
        [
            ("/docs", None),
            (CHANNEL_POOL_PATH, AccessLogHooks(excluded_paths={CHANNEL_POOL_PATH})),
        ],
        ids=["default-excluded", "hooks-excluded"],
    )
    def test_excluded_path_writes_nothing(
        self, access_app, access_records, path, hooks
    ):
        record_rejection(_http_scope(access_app(hooks), path), PAYLOAD_TOO_LARGE)

        assert access_records.lines() == []

    def test_access_logs_off_writes_nothing(self, app, access_records, mocker):
        mocker.patch.object(common_settings, "access_log_enabled", False)

        record_rejection(_http_scope(app), PAYLOAD_TOO_LARGE)

        assert access_records.lines() == []

    def test_non_http_scope_writes_nothing(self, app, access_records):
        record_rejection({"type": "websocket", "app": app}, PAYLOAD_TOO_LARGE)

        assert access_records.lines() == []

    @pytest.mark.parametrize(
        "lists",
        [{"exclude": ["get_resource"]}, {"include": ["get_item"]}],
        ids=["exclude", "include"],
    )
    def test_outside_the_layer_dropped_operation_writes_nothing(
        self, app, access_records, operation_filter, lists
    ):
        operation_filter(**lists)

        record_rejection(_http_scope(app), PAYLOAD_TOO_LARGE)

        assert access_records.lines() == []

    @pytest.mark.parametrize(
        "dropped, reported",
        [(True, set()), (False, {"x-big"})],
        ids=["dropped", "kept"],
    )
    def test_outside_the_layer_measures_headers_only_when_kept(
        self,
        access_app,
        access_records,
        access_log_headers,
        operation_filter,
        logger_warnings,
        dropped,
        reported,
    ):
        access_log_headers({"big": "x-big"})
        app = access_app()
        operation_filter(exclude=["get_resource"] if dropped else [])
        scope = _http_scope(app)
        scope["headers"] = [(b"x-big", b"a" * 1025)]

        record_rejection(scope, PAYLOAD_TOO_LARGE)

        assert (
            len(logger_warnings(HEADERS_LOGGER)),
            headers._omitted_for_length,
        ) == (len(reported), reported)

    def test_dropped_state_writes_nothing(self, access_log_enabled, access_records):
        scope = _http_scope(None)
        scope[access_log_middleware._STATE_KEY] = access_log_middleware._DROPPED

        record_rejection(scope, PAYLOAD_TOO_LARGE)

        assert access_records.lines() == []

    def test_failure_is_logged_not_raised(
        self, access_log_enabled, access_records, caplog, real_get_logger
    ):
        with caplog.at_level(logging.WARNING):
            record_rejection({"type": "http"}, PAYLOAD_TOO_LARGE)

        assert [record.getMessage() for record in caplog.records] == [
            "Could not record the rejection of a request: KeyError"
        ]


@pytest.fixture
def raw_app_records(access_log_enabled, access_records):
    """
    Return an async callable: one request to ``/raw`` through the access-log
    layer alone, whose inner app runs ``inner_action(scope)`` and answers 500.

    No route matches ``/raw``, so the request has no operation. It returns the
    record written.
    """

    async def _request(inner_action):
        async def inner(scope, receive, send):
            inner_action(scope)
            await send({"type": "http.response.start", "status": 500, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        harness = AsgiHarness(AccessLogMiddleware(inner), access_records)
        await harness.app(harness.scope("/raw"), harness.receive, harness.send)
        return access_records.record()

    return _request


class TestRecordErrorMessage:
    @pytest.mark.asyncio
    async def test_unknown_route_records_no_message(self, raw_app_records):
        record = await raw_app_records(
            lambda scope: record_error_message(scope, "failed")
        )

        assert record["response"] == {"status": 500}

    def test_rejection_message_wins(self, access_app, access_records):
        app = access_app()

        @app.get(REJECTING_PATH)
        def get_rejecting(request: Request):
            record_rejection(request.scope, PAYLOAD_TOO_LARGE, message="too large")
            raise BadRequestError("bad input")

        TestClient(app).get(REJECTING_PATH)

        assert access_records.record()["response"] == {
            "status": 400,
            "detail": {"message": "too large"},
        }

    @pytest.mark.parametrize(
        "state", [None, access_log_middleware._DROPPED], ids=["none", "dropped"]
    )
    def test_request_without_logged_state_is_left_alone(self, logger_warnings, state):
        scope = {"type": "http", access_log_middleware._STATE_KEY: state}

        record_error_message(scope, "failed")

        # Reading a state that is not a logged call would fail, which the
        # function reports as a WARNING; it must not get that far.
        assert (
            scope,
            logger_warnings(access_log_middleware.__name__),
        ) == ({"type": "http", access_log_middleware._STATE_KEY: state}, [])

    def test_failure_is_logged_not_raised(self, caplog, real_get_logger):
        with caplog.at_level(logging.WARNING):
            record_error_message(None, "failed")

        assert [record.getMessage() for record in caplog.records] == [
            "Could not record the error message of a request: AttributeError"
        ]
