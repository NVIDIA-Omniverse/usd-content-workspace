# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import grpc
import pytest
from grpc import StatusCode

from notification_common.access_log import AccessLogHooks
from notification_common.config.common_settings import common_settings
from notification_common.config.observability_config import (
    ACCESS_LOG_EXCLUDED_METHODS,
)
from notification_common.interceptors import access_log_interceptor
from notification_common.interceptors.access_log_interceptor import AccessLogInterceptor
from tests.interceptors.access_log_interceptor.conftest import (
    ABORT,
    ABORT_MESSAGE,
    BIDI,
    CAPABILITIES_V2ALPHA,
    CAPABILITIES_V2BETA,
    CAPABILITIES_V3,
    CLIENT_STREAM,
    FAILING_STREAM,
    HANGING_STREAM,
    RAISE,
    REFUSING_BIDI,
    REQUEST_BYTES,
    SERVER_STREAM,
    SET_CODE,
    UNARY,
    UNKNOWN,
    UNSERVED_PROBES,
    _call_details,
    _drain,
    _publish_event,
    _rpc_error,
)

# Tracing and metrics stay out, so only the access log is under test.
pytestmark = pytest.mark.usefixtures("plain_interceptors")


@pytest.mark.asyncio
class TestAccessLogInterceptor:
    class TestInterceptService:
        class TestUnary:
            async def test_ok_call_is_one_combined_record(
                self, harness, access_records
            ):
                await harness.unary(UNARY)(REQUEST_BYTES)

                assert await access_records.wait_for(1) == [
                    {
                        "transport": "gRPC",
                        "operation": "publish_event",
                        "endpoint": UNARY,
                        "request": {"params": {}},
                        "response": {"status": 0, "detail": {"code": "OK"}},
                    }
                ]

            async def test_status_set_on_the_context_is_recorded(
                self, harness, access_records
            ):
                await _rpc_error(harness.unary(SET_CODE)(REQUEST_BYTES))

                (record,) = await access_records.wait_for(1)
                assert record["response"] == {
                    "status": 5,
                    "detail": {"code": "NOT_FOUND", "message": "missing"},
                }

            async def test_abort_is_combined_with_the_decoded_message(
                self, harness, access_records
            ):
                await _rpc_error(harness.unary(ABORT)(REQUEST_BYTES))

                (record,) = await access_records.wait_for(1)
                assert (record["request"], record["response"]) == (
                    {"params": {}},
                    {
                        "status": 7,
                        "detail": {
                            "code": "PERMISSION_DENIED",
                            "message": ABORT_MESSAGE,
                        },
                    },
                )

            async def test_handler_exception_records_the_mapped_status(
                self, harness, access_records
            ):
                error = await _rpc_error(harness.unary(RAISE)(REQUEST_BYTES))

                (record,) = await access_records.wait_for(1)
                assert record["response"]["status"] == error.code().value[0]

            async def test_auth_refusal_is_one_call_level_record(
                self, serve, authentication, access_records
            ):
                authentication(True)
                harness = await serve()

                await _rpc_error(harness.unary(UNARY)(REQUEST_BYTES))

                assert await access_records.wait_for(1) == [
                    {
                        "transport": "gRPC",
                        "operation": "publish_event",
                        "endpoint": UNARY,
                        "response": {
                            "status": 16,
                            "detail": {
                                "code": "UNAUTHENTICATED",
                                "message": "No authentication token provided",
                            },
                        },
                    }
                ]

            async def test_unknown_method_has_status_12_and_no_operation(
                self, harness, access_records
            ):
                await _rpc_error(harness.unary(UNKNOWN)(REQUEST_BYTES))

                assert await access_records.wait_for(1) == [
                    {
                        "transport": "gRPC",
                        "endpoint": UNKNOWN,
                        "response": {
                            "status": 12,
                            "detail": {"code": "UNIMPLEMENTED"},
                        },
                    }
                ]

        class TestStreams:
            async def test_server_stream_is_an_opening_and_a_closing_record(
                self, harness, access_records
            ):
                await _drain(harness.unary_stream(SERVER_STREAM)(REQUEST_BYTES))

                assert await access_records.wait_for(2) == [
                    {
                        "transport": "gRPC",
                        "operation": "watch_events",
                        "endpoint": SERVER_STREAM,
                        "request": {"index": 0, "params": {}},
                    },
                    {
                        "transport": "gRPC",
                        "operation": "watch_events",
                        "endpoint": SERVER_STREAM,
                        "response": {
                            "final": True,
                            "status": 0,
                            "detail": {"code": "OK"},
                        },
                    },
                ]

            async def test_stream_exception_closes_with_the_status_received(
                self, harness, access_records
            ):
                error = await _rpc_error(
                    _drain(harness.unary_stream(FAILING_STREAM)(REQUEST_BYTES))
                )

                _, closing = await access_records.wait_for(2)
                assert (
                    closing["response"]["final"],
                    closing["response"]["status"],
                ) == (
                    True,
                    error.code().value[0],
                )

            async def test_client_cancel_mid_stream_writes_a_cancelled_closing(
                self, harness, access_records
            ):
                call = harness.unary_stream(HANGING_STREAM)(REQUEST_BYTES)
                await call.read()
                await harness.hang.entered.wait()

                call.cancel()

                _, closing = await access_records.wait_for(2)
                assert closing["response"] == {
                    "final": True,
                    "status": 1,
                    "detail": {"code": "CANCELLED"},
                }

            async def test_server_stop_with_an_open_stream_writes_the_closing(
                self, harness, access_records
            ):
                call = harness.unary_stream(HANGING_STREAM)(REQUEST_BYTES)
                await call.read()
                await harness.hang.entered.wait()

                await harness.server.stop(0)

                _, closing = await access_records.wait_for(2)
                assert (
                    closing["response"]["final"],
                    closing["response"]["status"],
                ) == (
                    True,
                    1,
                )

            async def test_client_stream_opens_on_its_first_message(
                self, harness, access_records
            ):
                await harness.stream_unary(CLIENT_STREAM)(
                    iter([REQUEST_BYTES, REQUEST_BYTES])
                )

                opening, closing = await access_records.wait_for(2)
                assert (opening["request"], closing["response"]["final"]) == (
                    {"index": 0, "params": {}},
                    True,
                )

            async def test_bidi_opens_on_its_first_pulled_message(
                self, serve, access_records
            ):
                seen = []

                def extractor(params_input):
                    seen.append(params_input.message)
                    return {"size": len(params_input.message)}

                harness = await serve(
                    AccessLogHooks(params_extractors={"stream_events": extractor})
                )

                await _drain(
                    harness.stream_stream(BIDI)(iter([REQUEST_BYTES, b"second"]))
                )

                opening, _ = await access_records.wait_for(2)
                assert (seen, opening["request"]) == (
                    [REQUEST_BYTES],
                    {"index": 0, "params": {"size": len(REQUEST_BYTES)}},
                )

            async def test_handler_refusing_before_pulling_writes_closing_only(
                self, harness, access_records
            ):
                await _rpc_error(
                    _drain(harness.stream_stream(REFUSING_BIDI)(iter([REQUEST_BYTES])))
                )

                assert [
                    record["response"] for record in await access_records.wait_for(1)
                ] == [
                    {
                        "final": True,
                        "status": 9,
                        "detail": {
                            "code": "FAILED_PRECONDITION",
                            "message": "not now",
                        },
                    }
                ]

            async def test_stream_refused_by_auth_is_one_call_level_record(
                self, serve, authentication, access_records
            ):
                authentication(True)
                harness = await serve()

                await _rpc_error(
                    _drain(harness.unary_stream(SERVER_STREAM)(REQUEST_BYTES))
                )

                (record,) = await access_records.wait_for(1)
                assert (set(record), record["response"]["status"]) == (
                    {"transport", "operation", "endpoint", "response"},
                    16,
                )

        class TestExclusions:
            @pytest.fixture
            def only_business_record(self, access_records):
                """
                Make a business call on a harness; return the endpoints recorded.

                The business call is the positive control after an excluded
                one: the record it writes shows the server was logging.
                """

                async def _check(harness):
                    await harness.unary(UNARY)(REQUEST_BYTES)
                    return [
                        record["endpoint"]
                        for record in await access_records.wait_for(1)
                    ]

                return _check

            @pytest.mark.parametrize(
                "method",
                [
                    method
                    for method in ACCESS_LOG_EXCLUDED_METHODS
                    if method not in UNSERVED_PROBES
                ]
                + [CAPABILITIES_V2ALPHA],
            )
            async def test_served_excluded_method_writes_no_record(
                self, harness, only_business_record, method
            ):
                await harness.unary(method)(REQUEST_BYTES)

                assert await only_business_record(harness) == [UNARY]

            @pytest.mark.parametrize(
                "method",
                [*UNSERVED_PROBES, CAPABILITIES_V2BETA, CAPABILITIES_V3],
                ids=["reflection-v1", "health-list", "v2beta", "v3"],
            )
            async def test_unserved_probe_writes_no_record(
                self, harness, only_business_record, method
            ):
                # Answered UNIMPLEMENTED, yet no unknown-method record either.
                error = await _rpc_error(harness.unary(method)(REQUEST_BYTES))

                assert (
                    error.code(),
                    await only_business_record(harness),
                ) == (StatusCode.UNIMPLEMENTED, [UNARY])

            async def test_unserved_v2alpha_probe_writes_no_record(
                self, serve, only_business_record
            ):
                harness = await serve(discovery=False)

                await _rpc_error(harness.unary(CAPABILITIES_V2ALPHA)(REQUEST_BYTES))

                assert await only_business_record(harness) == [UNARY]

            async def test_hooks_excluded_method_writes_no_record(
                self, serve, access_records
            ):
                harness = await serve(AccessLogHooks(excluded_methods={SET_CODE}))
                await _rpc_error(harness.unary(SET_CODE)(REQUEST_BYTES))
                await harness.unary(UNARY)(REQUEST_BYTES)

                assert [
                    record["endpoint"] for record in await access_records.wait_for(1)
                ] == [UNARY]

        class TestAccessLogsOff:
            async def test_no_record_is_written(self, serve, access_records, mocker):
                mocker.patch.object(common_settings, "access_log_enabled", False)
                harness = await serve()

                await harness.unary(UNARY)(REQUEST_BYTES)
                await _rpc_error(harness.unary(UNKNOWN)(REQUEST_BYTES))

                assert access_records.lines() == []

        class TestCallSetupFailure:
            """A call whose access-log state cannot be built, before a stub handler."""

            async def test_passes_the_call_through_without_a_record(
                self, access_records, mocker
            ):
                mocker.patch.object(
                    access_log_interceptor, "_GrpcCall", side_effect=RuntimeError
                )
                handler = grpc.unary_unary_rpc_method_handler(_publish_event)
                continuation = mocker.AsyncMock(return_value=handler)

                result = await AccessLogInterceptor().intercept_service(
                    continuation, _call_details(UNARY)
                )

                assert (result, access_records.lines()) == (handler, [])
