# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from grpc import StatusCode
from grpc.aio import AioRpcError

from notification_common.interceptors.metrics import server_metrics_interceptor
from notification_common.interceptors.metrics.server_metrics_interceptor import (
    RPC_SERVER_CALLS,
    RPC_SERVER_ACTIVE_REQUESTS,
    RPC_SERVER_ACTIVE_METHODS,
)

# Import the mock classes and metric helpers from the conftest
from tests.interceptors.metrics.conftest import (
    RPC_SERVER_DURATION,
    MockHandler,
    MockHandlerWithError,
    get_metric_by_name,
)
from tests.interceptors.metrics.server_metrics_interceptor.conftest import (
    assert_active_metrics_incremented,
    assert_error_recorded,
    assert_success_recorded,
    verify_active_metrics_zero,
    verify_metric_for_method,
)

# The OpenTelemetry SDK's default explicit bucket boundaries, which
# rpc.server.duration (milliseconds, no advisory) aggregates into: request-scale
# buckets whose top is 10 s.
SDK_DEFAULT_BOUNDS_MS = (
    0,
    5,
    10,
    25,
    50,
    75,
    100,
    250,
    500,
    750,
    1000,
    2500,
    5000,
    7500,
    10000,
)


class TestUnaryUnaryWrapper:
    @pytest.mark.asyncio
    async def test_records_calls_and_duration(
        self,
        interceptor,
        context,
        method_name,
        setup_record_mocks,
        unary_unary_handler,
    ):
        mock_record_success, mock_record_error = setup_record_mocks

        wrapped_handler = interceptor._wrap_unary_unary(
            unary_unary_handler.unary_unary, method_name
        )

        response = await wrapped_handler({"request": "data"}, context)
        assert response == "unary_response"

        assert_success_recorded(
            mock_record_success,
            mock_record_error,
            method_name,
            context.code(),
            is_streaming=False,
        )

    @pytest.mark.asyncio
    async def test_active_metrics_increment_during_call_and_zero_after(
        self, interceptor, meter, context, method_name, mocker
    ):
        mocker.patch.object(interceptor, "_record_success")
        mocker.patch.object(interceptor, "_record_error")

        _, metric_reader = meter

        class TestHandler(MockHandler):
            async def unary_unary(self, request, _context):
                # Check that the active metrics are incremented during processing
                assert_active_metrics_incremented(
                    metric_reader,
                    method_name,
                    [RPC_SERVER_ACTIVE_METHODS, RPC_SERVER_ACTIVE_REQUESTS],
                )
                return "response_data"

        handler = TestHandler()

        # Get the wrapped handler directly
        wrapped_handler = interceptor._wrap_unary_unary(
            handler.unary_unary, method_name
        )

        await wrapped_handler({"test": "data"}, context)

        verify_active_metrics_zero(metric_reader, method_name)

    @pytest.mark.asyncio
    async def test_request_and_response_size_metrics_are_recorded(
        self,
        interceptor,
        meter,
        context,
        method_name,
        unary_unary_handler,
    ):
        _, metric_reader = meter

        wrapped_handler = interceptor._wrap_unary_unary(
            unary_unary_handler.unary_unary, method_name
        )

        await wrapped_handler({"test": "data"}, context)

        verify_metric_for_method(metric_reader, "rpc.server.request.size", method_name)
        verify_metric_for_method(metric_reader, "rpc.server.response.size", method_name)

    @pytest.mark.asyncio
    async def test_metrics_include_correct_labels(
        self, interceptor, meter, context, unary_unary_handler
    ):
        _, metric_reader = meter
        method_name = "/test.Service/LabelsTest"

        wrapped_handler = interceptor._wrap_unary_unary(
            unary_unary_handler.unary_unary, method_name
        )

        await wrapped_handler({"test": "data"}, context)

        metric_reader.collect()
        calls_metric = get_metric_by_name(metric_reader, RPC_SERVER_CALLS)
        assert calls_metric is not None
        assert len(calls_metric.data.data_points) > 0

        data_point = calls_metric.data.data_points[0]
        attributes = dict(data_point.attributes)

        expected_labels = {
            "rpc.service": "Service",
            "rpc.method": "LabelsTest",
            "rpc.system": "grpc",
            "rpc.grpc.status_code": str(StatusCode.OK.value[0]),
        }

        for key, expected_value in expected_labels.items():
            assert key in attributes, f"{key} label missing"
            assert (
                attributes[key] == expected_value
            ), f"Expected {key}={expected_value}, got {attributes[key]}"

    @pytest.mark.asyncio
    async def test_error_handling_records_error_metrics(
        self, interceptor, context, method_name, setup_record_mocks
    ):
        mock_record_success, mock_record_error = setup_record_mocks

        class ErrorHandler(MockHandler):
            def __init__(self):
                super().__init__()

            async def unary_unary(self, request, _context):
                raise ValueError("Test error")

        handler = ErrorHandler()

        wrapped_handler = interceptor._wrap_unary_unary(
            handler.unary_unary, method_name
        )

        with pytest.raises(ValueError):
            await wrapped_handler({"request": "data"}, context)

        assert_error_recorded(
            mock_record_success, mock_record_error, method_name, is_streaming=False
        )

    @pytest.mark.asyncio
    async def test_active_counters_reset_after_error(
        self, interceptor, meter, context, grpc_internal_error, mocker
    ):
        mocker.patch.object(interceptor, "_record_success")
        mocker.patch.object(interceptor, "_record_error")

        _, metric_reader = meter
        method_name = "/test.Service/ResetCountersTest"

        class ErrorHandler(MockHandlerWithError):
            def __init__(self):
                super().__init__(grpc_internal_error)

        handler = ErrorHandler()

        wrapped_handler = interceptor._wrap_unary_unary(
            handler.unary_unary, method_name
        )

        with pytest.raises(Exception):
            await wrapped_handler({"test": "data"}, context)

        verify_active_metrics_zero(metric_reader, method_name)

    @pytest.mark.asyncio
    async def test_handles_rpc_error(
        self, interceptor, context, method_name, mock_rpc_error, mocker
    ):
        mock_rpc_err = mocker.patch.object(interceptor, "_handle_rpc_error")

        class ErrorHandler(MockHandler):
            def __init__(self):
                super().__init__()

            async def unary_unary(self, request, _context):
                raise mock_rpc_error

        handler = ErrorHandler()

        wrapped_handler = interceptor._wrap_unary_unary(
            handler.unary_unary, method_name
        )

        with pytest.raises(AioRpcError):
            await wrapped_handler({"request": "data"}, context)

        mock_rpc_err.assert_called_once()

    @pytest.mark.asyncio
    async def test_duration_is_in_milliseconds_with_request_scale_buckets(
        self, interceptor, meter, context, method_name, unary_unary_handler
    ):
        _, metric_reader = meter
        wrapped_handler = interceptor._wrap_unary_unary(
            unary_unary_handler.unary_unary, method_name
        )

        await wrapped_handler({"request": "data"}, context)

        metric = get_metric_by_name(metric_reader, RPC_SERVER_DURATION)
        (point,) = metric.data.data_points
        assert (metric.unit, tuple(point.explicit_bounds)) == (
            "ms",
            SDK_DEFAULT_BOUNDS_MS,
        )

    @pytest.mark.asyncio
    async def test_duration_is_recorded_in_milliseconds(
        self, interceptor, meter, context, method_name, mocker
    ):
        call_start_s = 1_700_000_000.0
        fake_time = mocker.patch.object(server_metrics_interceptor, "time")
        fake_time.time.return_value = call_start_s

        async def handler(request, _context):
            fake_time.time.return_value = call_start_s + 1.5
            return "response"

        wrapped_handler = interceptor._wrap_unary_unary(handler, method_name)

        await wrapped_handler({"request": "data"}, context)

        metric = get_metric_by_name(meter[1], RPC_SERVER_DURATION)
        (point,) = metric.data.data_points
        assert point.sum == 1500
