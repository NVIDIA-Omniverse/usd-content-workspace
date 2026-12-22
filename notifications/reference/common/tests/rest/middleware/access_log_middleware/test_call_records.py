# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

from notification_common.access_log import record_rejection
from notification_common.auth.principal_source import PrincipalSource
from notification_common.rest.middleware import access_log_middleware
from notification_common.rest.middleware.access_log_middleware import (
    AccessLogMiddleware,
)
from notification_common.rest.notification_rest_server import NotificationRestServer
from tests.rest.conftest import (
    PAYLOAD_TOO_LARGE,
    RESOURCE_PATH,
    AnswerPayloadTooLarge,
    RaiseRuntimeError,
)
from tests.rest.middleware.access_log_middleware.conftest import (
    AsgiHarness,
    FAILING_PATH,
    FEED_PATH,
    HANGING_FEED_PATH,
    ITEM_TEMPLATE,
    PLAIN_PATH,
    SLOW_PATH,
    TOO_LARGE_MESSAGE,
    UNPROCESSABLE_PATH,
    _rest_record,
)


class _OuterRejectingServer(NotificationRestServer):
    """A server with a 413 layer outside the library's layers."""

    def build_middleware_stack(self):
        return AnswerPayloadTooLarge(
            super().build_middleware_stack(), message=TOO_LARGE_MESSAGE, record=True
        )


class TestAccessLogMiddleware:
    class TestCall:
        class TestCombined:
            def test_ok_request_is_one_combined_record(self, client, access_records):
                client.get("/api/v1/items/7?q=x")

                assert access_records.records() == [
                    _rest_record(
                        f"GET {ITEM_TEMPLATE}",
                        operation="get_item",
                        request={"params": {"item_id": "7", "q": "x"}},
                        response={"status": 200},
                    )
                ]

            def test_undeclared_query_key_is_not_copied(self, client, access_records):
                client.get("/api/v1/items/7?q=x&extra=y")

                assert access_records.record()["request"]["params"] == {
                    "item_id": "7",
                    "q": "x",
                }

            def test_repeated_query_parameter_is_a_list(self, client, access_records):
                client.get("/api/v1/items/7?q=a&q=b")

                assert access_records.record()["request"]["params"]["q"] == [
                    "a",
                    "b",
                ]

            def test_operation_id_is_the_default_operation(
                self, client, access_records
            ):
                client.get("/api/v1/things/t")

                assert access_records.record()["operation"] == "getThing"

            def test_handler_raised_422_is_combined(self, client, access_records):
                client.get(UNPROCESSABLE_PATH)

                assert access_records.record() == _rest_record(
                    f"GET {UNPROCESSABLE_PATH}",
                    operation="get_unprocessable",
                    request={"params": {}},
                    response={"status": 422, "detail": {"message": "cannot process"}},
                )

            def test_handler_500_is_combined(self, client, access_records):
                client.get(FAILING_PATH)

                assert access_records.record() == _rest_record(
                    f"GET {FAILING_PATH}",
                    operation="get_failing",
                    request={"params": {}},
                    response={
                        "status": 500,
                        "detail": {"message": "Internal Server Error"},
                    },
                )

            def test_route_without_a_dependant_records_empty_params(
                self, client, access_records
            ):
                client.get(f"{PLAIN_PATH}?q=x")

                assert access_records.record()["request"] == {"params": {}}

        class TestCallLevel:
            def test_auth_401_has_the_operation_and_no_request(
                self, access_app, access_records
            ):
                TestClient(access_app(principal_source=PrincipalSource.JWT)).get(
                    RESOURCE_PATH
                )

                assert access_records.records() == [
                    _rest_record(
                        f"GET {RESOURCE_PATH}",
                        operation="get_resource",
                        response={
                            "status": 401,
                            "detail": {"message": "Invalid Authorization header"},
                        },
                    )
                ]

            def test_unknown_route_404_has_the_raw_endpoint(
                self, client, access_records
            ):
                client.get("/api/v1/nothing/here")

                assert access_records.records() == [
                    _rest_record("GET /api/v1/nothing/here", response={"status": 404})
                ]

            def test_wrong_method_405_has_the_raw_endpoint(
                self, client, access_records
            ):
                client.post("/api/v1/items/7")

                assert access_records.records() == [
                    _rest_record("POST /api/v1/items/7", response={"status": 405})
                ]

            def test_validation_422_has_the_operation_and_no_request(
                self, client, access_records
            ):
                client.get("/api/v1/items/not-a-number")

                assert access_records.records() == [
                    _rest_record(
                        f"GET {ITEM_TEMPLATE}",
                        operation="get_item",
                        response={"status": 422},
                    )
                ]

            def test_raising_middleware_is_a_500(self, access_app, access_records):
                app = access_app()
                app.add_middleware(RaiseRuntimeError)

                TestClient(app, raise_server_exceptions=False).get(RESOURCE_PATH)

                assert access_records.records() == [
                    _rest_record(
                        f"GET {RESOURCE_PATH}",
                        operation="get_resource",
                        response={"status": 500},
                    )
                ]

        class TestServiceRejections:
            def test_added_413_layer_is_recorded_without_record_rejection(
                self, access_app, access_records
            ):
                app = access_app()
                app.add_middleware(AnswerPayloadTooLarge)

                TestClient(app).get(RESOURCE_PATH)

                assert access_records.records() == [
                    _rest_record(
                        f"GET {RESOURCE_PATH}",
                        operation="get_resource",
                        response={"status": PAYLOAD_TOO_LARGE},
                    )
                ]

            def test_added_layer_calling_record_rejection_adds_its_message(
                self, access_app, access_records
            ):
                app = access_app()
                app.add_middleware(
                    AnswerPayloadTooLarge, message=TOO_LARGE_MESSAGE, record=True
                )

                TestClient(app).get(RESOURCE_PATH)

                assert access_records.records() == [
                    _rest_record(
                        f"GET {RESOURCE_PATH}",
                        operation="get_resource",
                        response={
                            "status": PAYLOAD_TOO_LARGE,
                            "detail": {"message": TOO_LARGE_MESSAGE},
                        },
                    )
                ]

            def test_layer_outside_the_library_layers_writes_one_record(
                self, access_log_enabled, access_records
            ):
                app = _OuterRejectingServer.create_app(
                    title="Test API", description="Test Description"
                )
                app.get(RESOURCE_PATH)(lambda: {"ok": True})

                TestClient(app).get(RESOURCE_PATH)

                assert access_records.records() == [
                    _rest_record(
                        f"GET {RESOURCE_PATH}",
                        operation="<lambda>",
                        response={
                            "status": PAYLOAD_TOO_LARGE,
                            "detail": {"message": TOO_LARGE_MESSAGE},
                        },
                    )
                ]

        class TestEventStream:
            def test_is_an_opening_and_a_closing_record(self, client, access_records):
                client.get(f"{FEED_PATH}?topic=t")

                endpoint = f"GET {FEED_PATH}"
                assert access_records.records() == [
                    _rest_record(
                        endpoint,
                        operation="get_feed",
                        request={"index": 0, "params": {"topic": "t"}},
                    ),
                    _rest_record(
                        endpoint,
                        operation="get_feed",
                        response={"final": True, "status": 200},
                    ),
                ]

            def test_validation_refusal_of_a_stream_route_is_call_level(
                self, client, access_records
            ):
                client.get(FEED_PATH)

                assert access_records.records() == [
                    _rest_record(
                        f"GET {FEED_PATH}",
                        operation="get_feed",
                        response={"status": 422},
                    )
                ]

            @pytest.mark.asyncio
            async def test_opening_is_written_before_the_response_starts(
                self, asgi, access_records
            ):
                asgi.start(HANGING_FEED_PATH)
                await asgi.body_sent.wait()

                assert asgi.records_at_start == 1

            @pytest.mark.asyncio
            async def test_cancel_mid_stream_writes_the_closing_record(
                self, asgi, access_records
            ):
                task = asgi.start(HANGING_FEED_PATH)
                await asgi.body_sent.wait()

                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                assert access_records.records()[-1]["response"] == {
                    "final": True,
                    "status": 200,
                }

            @pytest.mark.asyncio
            async def test_failed_send_mid_stream_writes_the_closing_record(
                self, asgi, access_records
            ):
                asgi.fail_body_with = OSError("client gone")

                with pytest.raises(OSError):
                    await asgi.start(HANGING_FEED_PATH)

                assert access_records.records()[-1]["response"] == {
                    "final": True,
                    "status": 200,
                }

        class TestNoResponseStarted:
            @pytest.mark.asyncio
            async def test_cancel_before_any_response_is_a_499(
                self, asgi, access_records
            ):
                task = asgi.start(SLOW_PATH)
                await asgi.app.hanging.entered.wait()

                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

                assert access_records.record()["response"] == {"status": 499}

            @pytest.mark.asyncio
            @pytest.mark.parametrize(
                "error",
                [OSError("client gone"), RuntimeError("bug")],
                ids=["os-error", "runtime-error"],
            )
            async def test_escaped_exception_is_a_500(
                self, access_log_enabled, access_records, error
            ):
                async def inner(scope, receive, send):
                    raise error

                harness = AsgiHarness(AccessLogMiddleware(inner), access_records)

                with pytest.raises(type(error)):
                    await harness.app(
                        harness.scope("/raw"), harness.receive, harness.send
                    )

                assert access_records.record() == _rest_record(
                    "GET /raw", response={"status": 500}
                )

            @pytest.mark.asyncio
            async def test_failed_send_of_the_start_keeps_the_app_status(
                self, access_log_enabled, access_records
            ):
                async def inner(scope, receive, send):
                    await send(
                        {"type": "http.response.start", "status": 201, "headers": []}
                    )

                harness = AsgiHarness(AccessLogMiddleware(inner), access_records)
                harness.fail_start_with = OSError("client gone")

                with pytest.raises(OSError):
                    await harness.app(
                        harness.scope("/raw"), harness.receive, harness.send
                    )

                assert access_records.record() == _rest_record(
                    "GET /raw", response={"status": 201}
                )

            @pytest.mark.asyncio
            async def test_rejection_without_a_response_records_its_status(
                self, access_log_enabled, access_records
            ):
                async def inner(scope, receive, send):
                    record_rejection(scope, PAYLOAD_TOO_LARGE, message="m")

                harness = AsgiHarness(AccessLogMiddleware(inner), access_records)

                await harness.app(harness.scope("/raw"), harness.receive, harness.send)

                assert access_records.record() == _rest_record(
                    "GET /raw",
                    response={"status": PAYLOAD_TOO_LARGE, "detail": {"message": "m"}},
                )

        class TestRecordFailures:
            def test_failing_call_setup_passes_the_request_through(
                self, client, access_records, mocker
            ):
                mocker.patch.object(
                    access_log_middleware, "_RestCall", side_effect=RuntimeError
                )

                response = client.get(RESOURCE_PATH)

                assert (response.status_code, access_records.lines()) == (200, [])

            def test_failing_record_build_does_not_fail_the_request(
                self, client, access_records, mocker
            ):
                mocker.patch.object(
                    access_log_middleware._RestCall,
                    "combined_records",
                    side_effect=RuntimeError,
                )

                response = client.get(RESOURCE_PATH)

                assert (response.status_code, access_records.lines()) == (200, [])

            def test_failing_record_build_is_logged_by_class(
                self, client, access_records, mocker, caplog, real_get_logger
            ):
                mocker.patch.object(
                    access_log_middleware._RestCall,
                    "combined_records",
                    side_effect=RuntimeError,
                )

                with caplog.at_level(logging.WARNING):
                    client.get(RESOURCE_PATH)

                assert [
                    record.getMessage()
                    for record in caplog.records
                    if record.name == access_log_middleware.__name__
                ] == ["Could not build an access record: RuntimeError"]
