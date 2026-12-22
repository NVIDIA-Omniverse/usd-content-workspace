# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import pytest
import pytest_asyncio
from unittest.mock import MagicMock

from grpc.aio import AioRpcError

from notification_common.interceptors.metrics import server_metrics_interceptor
from notification_common.interceptors.metrics.server_metrics_interceptor import (
    RPC_SERVER_ACTIVE_REQUESTS,
    RPC_SERVER_ACTIVE_METHODS,
    RPC_SERVER_ACTIVE_RESPONSES,
    RPC_SERVER_STREAM_DURATION,
)
from notification_common.observability.stream_duration import (
    STREAM_DURATION_BUCKETS_S,
)

# Import the mock classes and metric helpers from the conftest
from tests.interceptors.metrics.conftest import (
    RPC_SERVER_DURATION,
    MockHandler,
    MockHandlerWithError,
    MockStreamHandlerWithLateError,
    MockStreamHandlerWithRequestError,
    get_metric_by_name,
    one_call,
    recorded_calls,
)
from tests.interceptors.metrics.server_metrics_interceptor.conftest import (
    assert_active_metrics_incremented,
    assert_error_recorded,
    assert_success_recorded,
    verify_active_metrics_zero,
    verify_metric_for_method,
)


class TestUnaryStreamWrapper:

    @pytest_asyncio.fixture
    async def five_minute_stream(
        self, interceptor, meter, context, method_name, mocker, unary_stream_handler
    ):
        """Stream two responses while the interceptor's clock moves 300 s."""
        call_start_s = 1_700_000_000.0
        fake_time = mocker.patch.object(server_metrics_interceptor, "time")
        fake_time.time.return_value = call_start_s
        wrapped_handler = interceptor._wrap_unary_stream(
            unary_stream_handler.unary_stream, method_name
        )

        async for _ in wrapped_handler({"request": "data"}, context):
            fake_time.time.return_value = call_start_s + 300

        _, metric_reader = meter
        return metric_reader

    @pytest.mark.asyncio
    async def test_five_minute_stream_lands_in_a_finite_stream_bucket(
        self, five_minute_stream
    ):
        metric = get_metric_by_name(five_minute_stream, RPC_SERVER_STREAM_DURATION)
        (point,) = metric.data.data_points

        assert (
            metric.unit,
            tuple(point.explicit_bounds),
            point.count,
            point.sum,
            point.bucket_counts[-1],
        ) == ("s", STREAM_DURATION_BUCKETS_S, 1, 300, 0)

    @pytest.mark.asyncio
    async def test_five_minute_stream_records_no_request_duration(
        self, five_minute_stream, method_name
    ):
        summary = recorded_calls(five_minute_stream, method_name)

        assert summary[RPC_SERVER_DURATION] == 0

    @pytest.mark.asyncio
    async def test_records_success_as_a_streaming_call(
        self,
        interceptor,
        context,
        setup_record_mocks,
        unary_stream_handler,
    ):
        mock_record_success, mock_record_error = setup_record_mocks
        method_name = "/test.Service/TestStreamMethod"

        wrapped_handler = interceptor._wrap_unary_stream(
            unary_stream_handler.unary_stream, method_name
        )

        responses = []
        async for response in wrapped_handler({"request": "data"}, context):
            responses.append(response)

        assert responses == ["stream_response_1", "stream_response_2"]

        assert_success_recorded(
            mock_record_success,
            mock_record_error,
            method_name,
            context.code(),
            is_streaming=True,
        )

    @pytest.mark.asyncio
    async def test_active_responses_incremented_during_streaming_and_zeroed_after(
        self, interceptor, meter, context, mocker
    ):
        mocker.patch.object(interceptor, "_record_success")
        mocker.patch.object(interceptor, "_record_error")

        _, metric_reader = meter
        method_name = "/test.Service/ActiveResponsesTest"

        class TestStreamHandler(MockHandler):
            def __init__(self):
                super().__init__(response_streaming=True)

            async def unary_stream(self, request, _context):
                yield "response_1"

                assert_active_metrics_incremented(
                    metric_reader, method_name, [RPC_SERVER_ACTIVE_RESPONSES]
                )

                yield "response_2"

        handler = TestStreamHandler()
        wrapped_handler = interceptor._wrap_unary_stream(
            handler.unary_stream, method_name
        )

        responses = []
        async for response in wrapped_handler({"test": "data"}, context):
            responses.append(response)

        verify_active_metrics_zero(metric_reader, method_name)

    @pytest.mark.asyncio
    async def test_unary_stream_with_responses_then_error(
        self, interceptor, context, grpc_internal_error, setup_record_mocks
    ):
        mock_record_success, mock_record_error = setup_record_mocks
        method_name = "/test.Service/StreamWithLateErrorTest"

        class LateErrorStreamHandler(MockStreamHandlerWithLateError):
            def __init__(self):
                super().__init__(grpc_internal_error)

        handler = LateErrorStreamHandler()

        wrapped_handler = interceptor._wrap_unary_stream(
            handler.unary_stream, method_name
        )

        responses = []
        with pytest.raises(Exception) as exc_info:
            async for response in wrapped_handler({"test": "data"}, context):
                responses.append(response)

        assert exc_info.value == grpc_internal_error
        assert len(responses) == 2

        assert_error_recorded(
            mock_record_success, mock_record_error, method_name, is_streaming=True
        )

    @pytest.mark.asyncio
    async def test_responses_per_rpc_records_exact_counts(
        self, interceptor, meter, context, setup_record_mocks
    ):
        mock_record_success, mock_record_error = setup_record_mocks
        _, metric_reader = meter
        method_name = "/test.Service/ExactResponsesCountTest"

        class ExactResponseHandler(MockHandler):
            def __init__(self):
                super().__init__(response_streaming=True)

            async def unary_stream(self, request, _context):
                yield "response_1"
                yield "response_2"
                yield "response_3"

        handler = ExactResponseHandler()

        wrapped_handler = interceptor._wrap_unary_stream(
            handler.unary_stream, method_name
        )

        responses = []
        async for response in wrapped_handler({"test": "data"}, context):
            responses.append(response)

        assert len(responses) == 3

        verify_metric_for_method(
            metric_reader, "rpc.server.responses_per_rpc", method_name, expected_value=3
        )

        assert_success_recorded(
            mock_record_success,
            mock_record_error,
            method_name,
            context.code(),
            is_streaming=True,
        )

    @pytest.mark.asyncio
    async def test_handles_rpc_error(
        self, interceptor, context, method_name, mock_rpc_error, mocker
    ):
        mock_rpc_err = mocker.patch.object(interceptor, "_handle_rpc_error")

        class ErrorHandler(MockHandler):
            def __init__(self):
                super().__init__(response_streaming=True)

            async def unary_stream(self, request, _context):
                raise mock_rpc_error
                # noinspection PyUnreachableCode
                yield "This will not be reached"

        handler = ErrorHandler()

        wrapped_handler = interceptor._wrap_unary_stream(
            handler.unary_stream, method_name
        )

        with pytest.raises(AioRpcError):
            async for _ in wrapped_handler({"request": "data"}, context):
                pass

        mock_rpc_err.assert_called_once()


class TestStreamUnaryWrapper:

    @pytest.mark.asyncio
    async def test_records_metrics_and_requests_per_rpc(
        self,
        interceptor,
        context,
        stream_request_iterator,
        setup_record_mocks,
        stream_unary_handler,
    ):
        mock_record_success, mock_record_error = setup_record_mocks
        method_name = "/test.Service/TestStreamInputMethod"

        wrapped_handler = interceptor._wrap_stream_unary(
            stream_unary_handler.stream_unary, method_name
        )

        response = await wrapped_handler(stream_request_iterator, context)
        assert response == "Got 2 requests"

        assert_success_recorded(
            mock_record_success,
            mock_record_error,
            method_name,
            context.code(),
            is_streaming=True,
        )

    @pytest.mark.asyncio
    async def test_active_methods_decremented_after_completion(
        self,
        interceptor,
        meter,
        context,
        stream_request_iterator,
        mocker,
        stream_unary_handler,
    ):
        mocker.patch.object(interceptor, "_record_success")
        mocker.patch.object(interceptor, "_record_error")

        _, metric_reader = meter
        method_name = "/test.Service/ActiveMethodsTest"

        wrapped_handler = interceptor._wrap_stream_unary(
            stream_unary_handler.stream_unary, method_name
        )

        await wrapped_handler(stream_request_iterator, context)
        verify_active_metrics_zero(metric_reader, method_name)

    @pytest.mark.asyncio
    async def test_requests_per_rpc_records_exact_counts(
        self,
        interceptor,
        meter,
        context,
        setup_record_mocks,
        stream_unary_handler,
    ):
        mock_record_success, mock_record_error = setup_record_mocks
        _, metric_reader = meter
        method_name = "/test.Service/ExactRequestsCountTest"

        async def gen():
            yield "request_1"
            yield "request_2"
            yield "request_3"
            yield "request_4"

        stream_request_iterator = gen()

        wrapped_handler = interceptor._wrap_stream_unary(
            stream_unary_handler.stream_unary, method_name
        )

        await wrapped_handler(stream_request_iterator, context)

        verify_metric_for_method(
            metric_reader, "rpc.server.requests_per_rpc", method_name, expected_value=4
        )

        assert_success_recorded(
            mock_record_success,
            mock_record_error,
            method_name,
            context.code(),
            is_streaming=True,
        )

    @pytest.mark.asyncio
    async def test_active_requests_incremented_and_decremented_per_request(
        self, interceptor, meter, context, mocker
    ):
        mocker.patch.object(interceptor, "_record_success")
        mocker.patch.object(interceptor, "_record_error")

        _, metric_reader = meter
        method_name = "/test.Service/ActiveRequestsPerRequestTest"

        active_requests_values = []

        class TestHandler(MockHandler):
            def __init__(self):
                super().__init__(request_streaming=True)

            async def stream_unary(self, request_iterator, _context):
                requests = []
                async for request in request_iterator:
                    requests.append(request)

                    assert_active_metrics_incremented(
                        metric_reader, method_name, [RPC_SERVER_ACTIVE_REQUESTS]
                    )
                    active_requests = get_metric_by_name(
                        metric_reader, RPC_SERVER_ACTIVE_REQUESTS
                    )
                    if active_requests is not None:
                        active_requests_values.append(
                            sum(
                                dp.value
                                for dp in active_requests.data.data_points
                                if dict(dp.attributes).get("rpc.method")
                                == "ActiveRequestsPerRequestTest"
                            )
                        )

                return f"Got {len(requests)} requests"

        handler = TestHandler()

        async def gen():
            yield "request_1"
            yield "request_2"

        stream_request_iterator = gen()

        wrapped_handler = interceptor._wrap_stream_unary(
            handler.stream_unary, method_name
        )

        await wrapped_handler(stream_request_iterator, context)
        assert all(
            value > 0 for value in active_requests_values
        ), "Active requests counter should be positive while processing requests"

        verify_active_metrics_zero(metric_reader, method_name)

    @pytest.mark.asyncio
    async def test_stream_unary_with_error_during_requests(
        self,
        interceptor,
        context,
        stream_request_iterator,
        grpc_invalid_arg_error,
        setup_record_mocks,
    ):
        mock_record_success, mock_record_error = setup_record_mocks
        method_name = "/test.Service/StreamUnaryWithRequestErrorTest"

        class RequestErrorHandler(MockStreamHandlerWithRequestError):
            def __init__(self):
                super().__init__(grpc_invalid_arg_error)

        handler = RequestErrorHandler()

        wrapped_handler = interceptor._wrap_stream_unary(
            handler.stream_unary, method_name
        )

        with pytest.raises(Exception) as exc_info:
            await wrapped_handler(stream_request_iterator, context)

        assert exc_info.value == grpc_invalid_arg_error

        assert_error_recorded(
            mock_record_success, mock_record_error, method_name, is_streaming=True
        )

    @pytest.mark.asyncio
    async def test_handles_rpc_error(
        self,
        interceptor,
        context,
        method_name,
        stream_request_iterator,
        mock_rpc_error,
        mocker,
    ):
        mock_rpc_err = mocker.patch.object(interceptor, "_handle_rpc_error")

        class ErrorHandler(MockHandler):
            def __init__(self):
                super().__init__(request_streaming=True)

            async def stream_unary(self, request_iterator, _context):
                raise mock_rpc_error

        handler = ErrorHandler()

        wrapped_handler = interceptor._wrap_stream_unary(
            handler.stream_unary, method_name
        )

        with pytest.raises(AioRpcError):
            await wrapped_handler(stream_request_iterator, context)

        mock_rpc_err.assert_called_once()


class TestStreamStreamWrapper:
    @pytest.mark.asyncio
    async def test_records_metrics_and_message_counts(
        self,
        interceptor,
        context,
        stream_request_iterator,
        setup_record_mocks,
        stream_stream_handler,
    ):
        mock_record_success, mock_record_error = setup_record_mocks
        method_name = "/test.Service/TestBidiStreamMethod"

        wrapped_handler = interceptor._wrap_stream_stream(
            stream_stream_handler.stream_stream, method_name
        )

        responses = []
        async for response in wrapped_handler(stream_request_iterator, context):
            responses.append(response)

        assert responses == [
            "Response for stream_request_1",
            "Response for stream_request_2",
        ]

        assert_success_recorded(
            mock_record_success,
            mock_record_error,
            method_name,
            context.code(),
            is_streaming=True,
        )

    @pytest.mark.asyncio
    async def test_message_count_metrics_record_exact_counts(
        self,
        interceptor,
        meter,
        context,
        stream_request_iterator,
        setup_record_mocks,
        stream_stream_handler,
    ):
        mock_record_success, mock_record_error = setup_record_mocks
        _, metric_reader = meter
        method_name = "/test.Service/MessageCountTest"

        wrapped_handler = interceptor._wrap_stream_stream(
            stream_stream_handler.stream_stream, method_name
        )

        _ = []
        async for response in wrapped_handler(stream_request_iterator, context):
            _.append(response)

        verify_metric_for_method(
            metric_reader, "rpc.server.requests_per_rpc", method_name, expected_value=2
        )
        verify_metric_for_method(
            metric_reader, "rpc.server.responses_per_rpc", method_name, expected_value=2
        )

        assert_success_recorded(
            mock_record_success,
            mock_record_error,
            method_name,
            context.code(),
            is_streaming=True,
        )

    @pytest.mark.asyncio
    async def test_active_metrics_decremented_after_completion(
        self, interceptor, meter, context, stream_request_iterator, mocker
    ):
        mocker.patch.object(interceptor, "_record_success")
        mocker.patch.object(interceptor, "_record_error")

        _, metric_reader = meter
        method_name = "/test.Service/ActiveMetricsDecrementTest"

        class TestHandler(MockHandler):
            async def stream_stream(self, request_iterator, _context):
                async for request in request_iterator:
                    assert_active_metrics_incremented(
                        metric_reader,
                        method_name,
                        [
                            RPC_SERVER_ACTIVE_METHODS,
                            RPC_SERVER_ACTIVE_REQUESTS,
                            RPC_SERVER_ACTIVE_RESPONSES,
                        ],
                    )
                    yield f"Response for {request}"

        handler = TestHandler()
        wrapped_handler = interceptor._wrap_stream_stream(
            handler.stream_stream, method_name
        )

        responses = []
        async for response in wrapped_handler(stream_request_iterator, context):
            responses.append(response)

        verify_active_metrics_zero(metric_reader, method_name)

    @pytest.mark.asyncio
    async def test_stream_stream_with_early_error(
        self,
        interceptor,
        context,
        stream_request_iterator,
        grpc_internal_error,
        setup_record_mocks,
    ):
        mock_record_success, mock_record_error = setup_record_mocks
        method_name = "/test.Service/StreamStreamEarlyErrorTest"

        class EarlyErrorHandler(MockHandlerWithError):
            def __init__(self):
                super().__init__(
                    grpc_internal_error, request_streaming=True, response_streaming=True
                )

        handler = EarlyErrorHandler()
        wrapped_handler = interceptor._wrap_stream_stream(
            handler.stream_stream, method_name
        )

        # Call the handler expecting an error
        with pytest.raises(Exception) as exc_info:
            async for _ in wrapped_handler(stream_request_iterator, context):
                pass

        assert exc_info.value == grpc_internal_error

        # Verify recording methods were called correctly
        assert_error_recorded(
            mock_record_success, mock_record_error, method_name, is_streaming=True
        )

    @pytest.mark.asyncio
    async def test_stream_stream_with_error_in_response_iterator(
        self,
        interceptor,
        context,
        stream_request_iterator,
        grpc_internal_error,
        setup_record_mocks,
    ):
        mock_record_success, mock_record_error = setup_record_mocks
        method_name = "/test.Service/StreamStreamResponseErrorTest"

        class ResponseErrorHandler(MockHandler):
            def __init__(self):
                super().__init__(request_streaming=True, response_streaming=True)

            async def stream_stream(self, request_iterator, _context):
                requests = []
                async for request in request_iterator:
                    requests.append(request)

                yield "First response"
                raise grpc_internal_error

        handler = ResponseErrorHandler()
        wrapped_handler = interceptor._wrap_stream_stream(
            handler.stream_stream, method_name
        )

        responses = []
        with pytest.raises(Exception) as exc_info:
            async for response in wrapped_handler(stream_request_iterator, context):
                responses.append(response)

        assert exc_info.value == grpc_internal_error
        assert len(responses) == 1

        assert_error_recorded(
            mock_record_success, mock_record_error, method_name, is_streaming=True
        )

    @pytest.mark.asyncio
    async def test_handles_rpc_error(
        self,
        interceptor,
        context,
        method_name,
        stream_request_iterator,
        mock_rpc_error,
        mocker,
    ):
        mock_rpc_err = mocker.patch.object(interceptor, "_handle_rpc_error")

        class ErrorHandler(MockHandler):
            def __init__(self):
                super().__init__(request_streaming=True, response_streaming=True)

            async def stream_stream(self, request_iterator, _context):
                raise mock_rpc_error
                # noinspection PyUnreachableCode
                yield "This will not be reached"

        handler = ErrorHandler()

        wrapped_handler = interceptor._wrap_stream_stream(
            handler.stream_stream, method_name
        )

        with pytest.raises(AioRpcError):
            async for _ in wrapped_handler(stream_request_iterator, context):
                pass

        mock_rpc_err.assert_called_once()

    @pytest.mark.asyncio
    async def test_cancellation_before_the_first_request_records_once(
        self, interceptor, meter, context, method_name, stream_stream_handler
    ):
        """A bidirectional call the client cancels before sending anything
        still counts once and records its lifetime, without message counts."""
        _, metric_reader = meter

        async def cancelled_requests():
            raise asyncio.CancelledError()
            # noinspection PyUnreachableCode
            yield "never sent"

        wrapped_handler = interceptor._wrap_stream_stream(
            stream_stream_handler.stream_stream, method_name
        )

        with pytest.raises(asyncio.CancelledError):
            async for _ in wrapped_handler(cancelled_requests(), context):
                pass

        assert (
            recorded_calls(metric_reader, method_name),
            get_metric_by_name(metric_reader, "rpc.server.requests_per_rpc"),
        ) == (one_call(("1", "false"), RPC_SERVER_STREAM_DURATION), None)

    @pytest.mark.asyncio
    async def test_metrics_recorded_in_finally_block(
        self,
        interceptor,
        meter,
        context,
        stream_request_iterator,
        mocker,
        stream_stream_handler,
    ):
        mocker.patch.object(interceptor, "_record_success")
        mock_record_error = mocker.patch.object(interceptor, "_record_error")
        mock_record_error.side_effect = RuntimeError("Error in _record_error")

        _, metric_reader = meter
        method_name = "/test.Service/FinallyBlockTest"

        custom_error = RuntimeError("Error that bypasses normal metric recording")

        failing_context = MagicMock()
        failing_context.code.side_effect = custom_error

        wrapped_handler = interceptor._wrap_stream_stream(
            stream_stream_handler.stream_stream, method_name
        )

        with pytest.raises(RuntimeError):
            async for _ in wrapped_handler(stream_request_iterator, failing_context):
                pass

        verify_metric_for_method(
            metric_reader, "rpc.server.requests_per_rpc", method_name
        )
