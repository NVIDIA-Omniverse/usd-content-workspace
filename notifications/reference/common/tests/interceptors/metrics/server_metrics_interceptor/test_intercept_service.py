# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import contextlib
import pytest
from unittest.mock import MagicMock

from grpc import StatusCode
from grpc.aio import AbortError, AioRpcError

from notification_common.config.observability_config import EXCLUDE_METHODS
from notification_common.interceptors.metrics.server_metrics_interceptor import (
    RPC_SERVER_CALLS,
    RPC_SERVER_STREAM_DURATION,
)

# Import the mock classes and metric helpers from the conftest
from tests.interceptors.metrics.conftest import (
    RPC_SERVER_DURATION,
    MockHandler,
    get_metric_by_name,
    one_call,
    recorded_calls,
)
from tests.interceptors.metrics.server_metrics_interceptor.conftest import (
    verify_metric_for_method,
)

UNARY_KIND = "unary_unary"
STREAMING_KINDS = ["unary_stream", "stream_unary", "stream_stream"]
RESPONSE_STREAMING_KINDS = ["unary_stream", "stream_stream"]

# Each way a call can end other than an early close, with the
# (rpc.grpc.status_code, rpc.grpc.server_error) labels it must be recorded with.
# The exceptions are built per test, so that no test sees another's traceback.
EXIT_PATHS = [
    pytest.param(lambda: None, ("0", "false"), id="ok"),
    pytest.param(lambda: ValueError("boom"), ("2", "true"), id="exception"),
    pytest.param(
        lambda: AioRpcError(
            StatusCode.NOT_FOUND, initial_metadata=(), trailing_metadata=()
        ),
        ("5", "false"),
        id="aio-rpc-error",
    ),
    pytest.param(asyncio.CancelledError, ("1", "false"), id="cancelled"),
]


class ExitPathHandler(MockHandler):
    """
    A handler of the given kind that ends its call through ``exception``.

    It reads every request and returns, or yields, one response, then raises
    ``exception``, or ends normally when that is None.
    """

    def __init__(self, kind, exception=None):
        super().__init__(
            request_streaming=kind.startswith("stream_"),
            response_streaming=kind.endswith("_stream"),
        )
        self.exception = exception

    def _end(self):
        if self.exception is not None:
            raise self.exception

    async def unary_unary(self, request, context):
        self._end()
        return "response"

    async def unary_stream(self, request, context):
        yield "response"
        self._end()

    async def stream_unary(self, request_iterator, context):
        async for _ in request_iterator:
            pass
        self._end()
        return "response"

    async def stream_stream(self, request_iterator, context):
        async for _ in request_iterator:
            pass
        yield "response"
        self._end()


async def finish(kind, call):
    """Run a started call to its end, as grpc.aio would."""
    if kind.endswith("_stream"):
        return [response async for response in call]
    return await call


class TestServerMetricsInterceptor:
    @pytest.fixture
    def call_details_factory(self):
        def _create_call_details(method):
            class CallDetails:
                def __init__(self, method):
                    self.method = method

            return CallDetails(method)

        return _create_call_details

    @pytest.fixture
    def mock_continuation(self, mocker, unary_unary_handler):
        return mocker.AsyncMock(return_value=unary_unary_handler)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "handler_fixture_name, expected_wrapper",
        [
            ("unary_unary_handler", "_wrap_unary_unary"),
            ("unary_stream_handler", "_wrap_unary_stream"),
            ("stream_unary_handler", "_wrap_stream_unary"),
            ("stream_stream_handler", "_wrap_stream_stream"),
        ],
    )
    async def test_intercept_service_returns_correct_handler(
        self,
        interceptor,
        method_name,
        mocker,
        handler_fixture_name,
        expected_wrapper,
        request,
    ):
        # Get the actual handler fixture using pytest's request.getfixturevalue
        handler = request.getfixturevalue(handler_fixture_name)

        # Create a dict of all wrapper methods with mocks
        wrapper_methods = {
            "_wrap_unary_unary": mocker.patch.object(interceptor, "_wrap_unary_unary"),
            "_wrap_unary_stream": mocker.patch.object(
                interceptor, "_wrap_unary_stream"
            ),
            "_wrap_stream_unary": mocker.patch.object(
                interceptor, "_wrap_stream_unary"
            ),
            "_wrap_stream_stream": mocker.patch.object(
                interceptor, "_wrap_stream_stream"
            ),
        }

        async def continuation(_call_details):
            return handler

        await interceptor.intercept_service(continuation, MagicMock(method=method_name))

        for wrapper_name, mock_method in wrapper_methods.items():
            if wrapper_name == expected_wrapper:
                mock_method.assert_called_once()
            else:
                mock_method.assert_not_called()

    @pytest.mark.asyncio
    async def test_none_handler_returns_none_without_errors(self, interceptor):

        async def continuation(_call_details):
            return None

        result = await interceptor.intercept_service(
            continuation, MagicMock(method="/test.Service/NonExistentMethod")
        )
        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("excluded_method", EXCLUDE_METHODS)
    async def test_excludes_health_check_and_reflection_endpoints(
        self,
        interceptor,
        meter,
        excluded_method,
        call_details_factory,
        mock_continuation,
    ):
        _, metric_reader = meter

        call_details = call_details_factory(excluded_method)
        await interceptor.intercept_service(mock_continuation, call_details)

        # Verify no metrics were recorded
        metric_reader.collect()
        metric = get_metric_by_name(metric_reader, RPC_SERVER_CALLS)

        assert metric is None

    @pytest.mark.asyncio
    async def test_processes_regular_endpoints(
        self,
        interceptor,
        meter,
        method_name,
        call_details_factory,
        mock_continuation,
        context,
    ):
        _, metric_reader = meter

        call_details = call_details_factory(method_name)
        result = await interceptor.intercept_service(mock_continuation, call_details)

        assert result != mock_continuation.return_value

        await result.unary_unary({"test": "data"}, context)

        verify_metric_for_method(metric_reader, RPC_SERVER_CALLS, method_name)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "handler_fixture_name, is_streaming",
        [("unary_unary_handler", False), ("unary_stream_handler", True)],
    )
    async def test_unary_request_deserializer_is_wrapped(
        self,
        interceptor,
        method_name,
        mocker,
        call_details_factory,
        handler_fixture_name,
        is_streaming,
        request,
    ):
        handler = request.getfixturevalue(handler_fixture_name)
        handler.request_deserializer = bytes.decode
        wrap = mocker.patch.object(interceptor, "_wrap_deserializer")

        result = await interceptor.intercept_service(
            mocker.AsyncMock(return_value=handler), call_details_factory(method_name)
        )

        assert (result.request_deserializer, wrap.call_args) == (
            wrap.return_value,
            mocker.call(bytes.decode, method_name, is_streaming=is_streaming),
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "handler_fixture_name", ["stream_unary_handler", "stream_stream_handler"]
    )
    async def test_stream_request_deserializer_is_not_wrapped(
        self,
        interceptor,
        method_name,
        mocker,
        call_details_factory,
        handler_fixture_name,
        request,
    ):
        handler = request.getfixturevalue(handler_fixture_name)
        handler.request_deserializer = bytes.decode

        result = await interceptor.intercept_service(
            mocker.AsyncMock(return_value=handler), call_details_factory(method_name)
        )

        assert result.request_deserializer is bytes.decode

    @pytest.fixture
    def start_call(self, interceptor, context, call_details_factory, method_name):
        """
        Start a call of the given kind through intercept_service.

        Returns the coroutine or async generator that grpc.aio would await or
        iterate, already given its request (or a stream of two requests).
        """

        async def _start(handler, kind):
            async def continuation(_call_details):
                return handler

            rpc_handler = await interceptor.intercept_service(
                continuation, call_details_factory(method_name)
            )

            async def requests():
                yield "request_1"
                yield "request_2"

            request = requests() if kind.startswith("stream_") else "request"
            return getattr(rpc_handler, kind)(request, context)

        return _start

    @pytest.fixture
    def run_call(self, start_call):
        """Run a call of the given kind to its end, expecting ``exception``."""

        async def _run(kind, exception=None):
            call = await start_call(ExitPathHandler(kind, exception), kind)
            expectation = (
                contextlib.nullcontext()
                if exception is None
                else pytest.raises(type(exception))
            )
            with expectation:
                await finish(kind, call)

        return _run

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make_exception, labels", EXIT_PATHS)
    @pytest.mark.parametrize("kind", STREAMING_KINDS)
    async def test_streaming_call_records_once_in_stream_duration(
        self, run_call, meter, method_name, kind, make_exception, labels
    ):
        _, metric_reader = meter

        await run_call(kind, make_exception())

        assert recorded_calls(metric_reader, method_name) == one_call(
            labels, RPC_SERVER_STREAM_DURATION
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make_exception, labels", EXIT_PATHS)
    async def test_unary_call_records_once_in_duration(
        self, run_call, meter, method_name, make_exception, labels
    ):
        _, metric_reader = meter

        await run_call(UNARY_KIND, make_exception())

        assert recorded_calls(metric_reader, method_name) == one_call(
            labels, RPC_SERVER_DURATION
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", RESPONSE_STREAMING_KINDS)
    async def test_response_stream_closed_early_records_once_as_cancelled(
        self, start_call, meter, method_name, kind
    ):
        _, metric_reader = meter
        call = await start_call(ExitPathHandler(kind), kind)

        await anext(call)
        await call.aclose()

        assert recorded_calls(metric_reader, method_name) == one_call(
            ("1", "false"), RPC_SERVER_STREAM_DURATION
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", [UNARY_KIND, *STREAMING_KINDS])
    async def test_exception_after_an_abort_carries_the_abort_status(
        self, run_call, meter, context, method_name, kind
    ):
        _, metric_reader = meter
        context.code.return_value = StatusCode.UNAUTHENTICATED

        await run_call(kind, AbortError())

        calls = recorded_calls(metric_reader, method_name)[RPC_SERVER_CALLS]
        assert calls == {("16", "false"): 1}
