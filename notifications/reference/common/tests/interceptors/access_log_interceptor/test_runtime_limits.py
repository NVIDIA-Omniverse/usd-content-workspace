# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
import pytest_asyncio
from grpc import StatusCode

from notification_common.interceptors.metrics.server_metrics_interceptor import (
    RPC_SERVER_CALLS,
    RPC_SERVER_STREAM_DURATION,
)
from tests.interceptors.metrics.conftest import (
    RPC_SERVER_DURATION,
    one_call,
    recorded_calls,
)
from tests.interceptors.access_log_interceptor.conftest import (
    BIDI,
    CLIENT_STREAM,
    REQUEST_BYTES,
    SERVER_STREAM,
    SET_CODE,
    UNARY,
    _call_stream_stream,
    _call_stream_unary,
    _call_unary,
    _call_unary_stream,
    _rpc_error,
)

# Tracing and metrics stay out, so only the access log is under test.
pytestmark = pytest.mark.usefixtures("plain_interceptors")
#: The largest request message the size-limited server accepts, in bytes.
MAX_RECEIVE_BYTES = 100
#: A request message over ``MAX_RECEIVE_BYTES``, which the gRPC core refuses.
OVERSIZED = b"x" * (MAX_RECEIVE_BYTES * 10)


@pytest.mark.asyncio
class TestAccessLogInterceptor:
    class TestInterceptService:
        class TestGrpcRuntimeLimitOversizedRequest:
            """
            Document how the gRPC runtime handles a message over the size limit.

            These tests pin what grpc.aio does, not what the access log would
            ideally record: the core refuses the message before Python sees it.
            For a unary request the interceptors resolve the handler, but the
            runtime drops the call before it decodes the request, so no handler
            wrapper runs and the call writes no record and no metric. This is
            the same path the runtime takes for a unary call cancelled right
            after it starts. For a stream request the core ends the request
            stream as a client half-close would, so the handler returns normally:
            the closing record and the rpc.server.calls sample both say OK while
            the client receives RESOURCE_EXHAUSTED.
            """

            @pytest_asyncio.fixture
            async def limited(self, serve, grpc_metrics):
                """A server with both interceptors and a small receive limit."""
                return await serve(
                    options=[("grpc.max_receive_message_length", MAX_RECEIVE_BYTES)]
                )

            @pytest.mark.parametrize(
                "method, call",
                [
                    (CLIENT_STREAM, _call_stream_unary),
                    (BIDI, _call_stream_stream),
                ],
                ids=["stream-unary", "bidi"],
            )
            async def test_runtime_limit_stream_client_receives_resource_exhausted(
                self, limited, method, call
            ):
                error = await _rpc_error(call(limited, method, OVERSIZED))

                assert error.code() is StatusCode.RESOURCE_EXHAUSTED

            @pytest.mark.parametrize(
                "method, call",
                [
                    (CLIENT_STREAM, _call_stream_unary),
                    (BIDI, _call_stream_stream),
                ],
                ids=["stream-unary", "bidi"],
            )
            async def test_runtime_limit_stream_closes_with_an_ok_record(
                self, limited, access_records, method, call
            ):
                await _rpc_error(call(limited, method, OVERSIZED))
                # A business call afterwards shows that nothing else was written.
                await limited.unary(UNARY)(REQUEST_BYTES)

                records = await access_records.wait_for(2)
                assert (
                    [record["endpoint"] for record in records],
                    records[0]["response"],
                ) == (
                    [method, UNARY],
                    {"final": True, "status": 0, "detail": {"code": "OK"}},
                )

            @pytest.mark.parametrize(
                "method, call",
                [
                    (CLIENT_STREAM, _call_stream_unary),
                    (BIDI, _call_stream_stream),
                ],
                ids=["stream-unary", "bidi"],
            )
            async def test_runtime_limit_stream_metric_is_an_ok_stream_call(
                self, limited, grpc_metrics, access_records, method, call
            ):
                await _rpc_error(call(limited, method, OVERSIZED))
                await access_records.wait_for(1)

                # Measured on grpc 1.78: the metrics interceptor also sees a
                # normal return, so the call is labelled OK, not
                # RESOURCE_EXHAUSTED, and timed as a stream.
                assert recorded_calls(grpc_metrics, method) == one_call(
                    ("0", "false"), RPC_SERVER_STREAM_DURATION
                )

            @pytest.mark.parametrize(
                "method, call",
                [
                    (UNARY, _call_unary),
                    (SERVER_STREAM, _call_unary_stream),
                ],
                ids=["unary-unary", "unary-stream"],
            )
            async def test_runtime_limit_unary_writes_no_record_and_no_metric(
                self, limited, grpc_metrics, access_records, method, call
            ):
                error = await _rpc_error(call(limited, method, OVERSIZED))
                # A business call to another method shows that the oversized
                # call wrote nothing before it.
                await _rpc_error(limited.unary(SET_CODE)(REQUEST_BYTES))

                records = await access_records.wait_for(1)
                assert (
                    error.code(),
                    [record["endpoint"] for record in records],
                    recorded_calls(grpc_metrics, method),
                ) == (
                    StatusCode.RESOURCE_EXHAUSTED,
                    [SET_CODE],
                    {
                        RPC_SERVER_CALLS: {},
                        RPC_SERVER_DURATION: 0,
                        RPC_SERVER_STREAM_DURATION: 0,
                    },
                )
