# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import grpc
import pytest
from grpc import StatusCode

from notification_common.access_log import AccessLogHooks
from notification_common.config.common_settings import common_settings
from notification_common.interceptors.access_log_interceptor import AccessLogInterceptor
from notification_common.interceptors.metrics.server_metrics_interceptor import (
    RPC_SERVER_STREAM_DURATION,
)
from tests.interceptors.metrics.conftest import (
    RPC_SERVER_DURATION,
    one_call,
    recorded_calls,
)
from tests.interceptors.access_log_interceptor.conftest import (
    DECODE_BIDI,
    DECODE_CLIENT_STREAM,
    DECODE_SERVER_STREAM,
    DECODE_UNARY,
    PAYLOAD_SENTINEL,
    REQUEST_BYTES,
    UNARY,
    UNDECODABLE,
    _batch_publish_events,
    _call_details,
    _call_stream_stream,
    _call_stream_unary,
    _call_unary,
    _call_unary_stream,
    _publish_event,
    _rpc_error,
    _stream_events,
    _strict_decode,
    _watch_events,
)

# Tracing and metrics stay out, so only the access log is under test.
pytestmark = pytest.mark.usefixtures("plain_interceptors")


@pytest.mark.asyncio
class TestAccessLogInterceptor:
    class TestInterceptService:
        class TestUndecodableRequest:
            @pytest.mark.parametrize(
                "method, operation, call",
                [
                    (DECODE_UNARY, "decode_publish", _call_unary),
                    (DECODE_SERVER_STREAM, "decode_watch", _call_unary_stream),
                ],
                ids=["unary-unary", "unary-stream"],
            )
            async def test_unary_request_is_one_call_level_record(
                self, harness, access_records, method, operation, call
            ):
                await _rpc_error(call(harness, method, UNDECODABLE))
                # A business call afterwards shows that nothing else was written.
                await harness.unary(UNARY)(REQUEST_BYTES)

                records = await access_records.wait_for(2)
                assert (records[0], [record["endpoint"] for record in records]) == (
                    {
                        "transport": "gRPC",
                        "operation": operation,
                        "endpoint": method,
                        "response": {
                            "status": 2,
                            "detail": {
                                "code": "UNKNOWN",
                                "message": "Could not deserialize the request: "
                                "_UndecodableError",
                            },
                        },
                    },
                    [method, UNARY],
                )

            @pytest.mark.parametrize(
                "method, call",
                [
                    (DECODE_UNARY, _call_unary),
                    (DECODE_SERVER_STREAM, _call_unary_stream),
                ],
                ids=["unary-unary", "unary-stream"],
            )
            async def test_client_receives_unknown(self, harness, method, call):
                error = await _rpc_error(call(harness, method, UNDECODABLE))

                assert error.code() is StatusCode.UNKNOWN

            @pytest.mark.parametrize(
                "method, call",
                [
                    (DECODE_UNARY, _call_unary),
                    (DECODE_SERVER_STREAM, _call_unary_stream),
                ],
                ids=["unary-unary", "unary-stream"],
            )
            async def test_payload_never_reaches_the_record(
                self, harness, access_records, method, call
            ):
                await _rpc_error(call(harness, method, UNDECODABLE))
                await access_records.wait_for(1)

                assert PAYLOAD_SENTINEL not in access_records.text()

            async def test_decodable_request_is_recorded_as_usual(
                self, harness, access_records
            ):
                await harness.unary(DECODE_UNARY)(REQUEST_BYTES)

                (record,) = await access_records.wait_for(1)
                assert (record["request"], record["response"]) == (
                    {"params": {}},
                    {"status": 0, "detail": {"code": "OK"}},
                )

            @pytest.mark.parametrize(
                "method, call",
                [
                    (DECODE_CLIENT_STREAM, _call_stream_unary),
                    (DECODE_BIDI, _call_stream_stream),
                ],
                ids=["stream-unary", "bidi"],
            )
            async def test_stream_request_ends_with_its_closing_record(
                self, harness, access_records, method, call
            ):
                error = await _rpc_error(call(harness, method, UNDECODABLE))
                await harness.unary(UNARY)(REQUEST_BYTES)

                records = await access_records.wait_for(2)
                assert (
                    [record["endpoint"] for record in records],
                    records[0]["response"],
                ) == (
                    [method, UNARY],
                    {
                        "final": True,
                        "status": 13,
                        "detail": {
                            "code": "INTERNAL",
                            # What ExceptionInterceptor sent the client.
                            "message": error.details(),
                        },
                    },
                )

            async def test_excluded_method_writes_no_record(
                self, serve, access_records
            ):
                harness = await serve(AccessLogHooks(excluded_methods={DECODE_UNARY}))

                await _rpc_error(harness.unary(DECODE_UNARY)(UNDECODABLE))
                await harness.unary(UNARY)(REQUEST_BYTES)

                assert [
                    record["endpoint"] for record in await access_records.wait_for(1)
                ] == [UNARY]

            async def test_access_logs_off_writes_no_record(
                self, serve, access_records, mocker
            ):
                mocker.patch.object(common_settings, "access_log_enabled", False)
                harness = await serve()

                error = await _rpc_error(harness.unary(DECODE_UNARY)(UNDECODABLE))

                assert (error.code(), access_records.lines()) == (
                    StatusCode.UNKNOWN,
                    [],
                )

        class TestUndecodableMetrics:
            """The metrics interceptor's twin of the record, both installed."""

            @pytest.mark.parametrize(
                "method, call, duration_metric",
                [
                    (DECODE_UNARY, _call_unary, RPC_SERVER_DURATION),
                    (
                        DECODE_SERVER_STREAM,
                        _call_unary_stream,
                        RPC_SERVER_STREAM_DURATION,
                    ),
                ],
                ids=["unary-unary", "unary-stream"],
            )
            # The header-forwarding interceptor sits between the access-log and
            # metrics interceptors when headers are listed, and must leave the
            # handler's request deserializer to them unchanged.
            @pytest.mark.parametrize(
                "forwarding",
                [None, "forwarded_header_listed"],
                ids=["no-forwarding", "forwarding"],
            )
            async def test_unary_request_is_one_unknown_call(
                self,
                request,
                serve,
                grpc_metrics,
                access_records,
                method,
                call,
                duration_metric,
                forwarding,
            ):
                if forwarding is not None:
                    request.getfixturevalue(forwarding)
                harness = await serve()

                await _rpc_error(call(harness, method, UNDECODABLE))
                await access_records.wait_for(1)

                # UNKNOWN is what the client receives; the fault is the client's.
                assert recorded_calls(grpc_metrics, method) == one_call(
                    ("2", "false"), duration_metric
                )

            @pytest.mark.parametrize(
                "method, call",
                [
                    (DECODE_CLIENT_STREAM, _call_stream_unary),
                    (DECODE_BIDI, _call_stream_stream),
                ],
                ids=["stream-unary", "bidi"],
            )
            async def test_stream_request_is_one_internal_server_error_call(
                self, serve, grpc_metrics, access_records, method, call
            ):
                harness = await serve()

                await _rpc_error(call(harness, method, UNDECODABLE))
                await access_records.wait_for(1)

                # A stream request is decoded inside its request iterator, so
                # its decode failure ends like a handler's exception: INTERNAL,
                # labelled a server error from the status code.
                assert recorded_calls(grpc_metrics, method) == one_call(
                    ("13", "true"), RPC_SERVER_STREAM_DURATION
                )

        @pytest.mark.usefixtures("forwarded_header_listed")
        class TestUndecodableWithHeaderForwarding:
            """
            The access record of an undecodable request with the
            header-forwarding interceptor installed between the access-log and
            metrics interceptors, which must leave the handler's request
            deserializer to them unchanged. The metrics side is parametrized
            in ``TestUndecodableMetrics``.
            """

            async def test_unary_request_is_one_unknown_record(
                self, serve, grpc_metrics, access_records
            ):
                harness = await serve()

                await _rpc_error(_call_unary(harness, DECODE_UNARY, UNDECODABLE))
                (record,) = await access_records.wait_for(1)

                assert record["response"]["detail"]["code"] == "UNKNOWN"

        class TestRequestDeserializer:
            """What the runtime is handed to decode a request, given a stub handler."""

            @pytest.mark.parametrize(
                "make_handler, behavior",
                [
                    (grpc.unary_unary_rpc_method_handler, _publish_event),
                    (grpc.unary_stream_rpc_method_handler, _watch_events),
                ],
                ids=["unary-unary", "unary-stream"],
            )
            async def test_unary_request_deserializer_is_wrapped(
                self, mocker, make_handler, behavior
            ):
                handler = make_handler(behavior, request_deserializer=_strict_decode)

                result = await AccessLogInterceptor().intercept_service(
                    mocker.AsyncMock(return_value=handler), _call_details(DECODE_UNARY)
                )

                deserialize = result.request_deserializer
                assert (
                    deserialize is _strict_decode,
                    deserialize(REQUEST_BYTES),
                ) == (False, REQUEST_BYTES)

            @pytest.mark.parametrize(
                "make_handler, behavior",
                [
                    (grpc.stream_unary_rpc_method_handler, _batch_publish_events),
                    (grpc.stream_stream_rpc_method_handler, _stream_events),
                ],
                ids=["stream-unary", "bidi"],
            )
            async def test_stream_request_deserializer_is_not_wrapped(
                self, mocker, make_handler, behavior
            ):
                handler = make_handler(behavior, request_deserializer=_strict_decode)

                result = await AccessLogInterceptor().intercept_service(
                    mocker.AsyncMock(return_value=handler), _call_details(DECODE_BIDI)
                )

                assert result.request_deserializer is _strict_decode

            @pytest.mark.parametrize(
                "make_handler, behavior",
                [
                    (grpc.unary_unary_rpc_method_handler, _publish_event),
                    (grpc.unary_stream_rpc_method_handler, _watch_events),
                ],
                ids=["unary-unary", "unary-stream"],
            )
            async def test_no_deserializer_passes_through(
                self, mocker, make_handler, behavior
            ):
                handler = make_handler(behavior)

                result = await AccessLogInterceptor().intercept_service(
                    mocker.AsyncMock(return_value=handler), _call_details(UNARY)
                )

                assert result.request_deserializer is None

            async def test_excluded_method_keeps_the_handler_itself(self, mocker):
                handler = grpc.unary_unary_rpc_method_handler(
                    _publish_event, request_deserializer=_strict_decode
                )

                result = await AccessLogInterceptor(
                    AccessLogHooks(excluded_methods={DECODE_UNARY})
                ).intercept_service(
                    mocker.AsyncMock(return_value=handler), _call_details(DECODE_UNARY)
                )

                assert result is handler
