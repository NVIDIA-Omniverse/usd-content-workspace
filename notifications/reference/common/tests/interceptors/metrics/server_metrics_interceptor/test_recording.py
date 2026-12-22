# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from unittest.mock import MagicMock, ANY
import time

from grpc import StatusCode
from grpc.aio import AioRpcError

from notification_common.interceptors.metrics.server_metrics_interceptor import (
    RPC_SERVER_CALLS,
    RPC_SERVER_STREAM_DURATION,
)

# Import the mock classes and metric helpers from the conftest
from tests.interceptors.metrics.conftest import (
    RPC_SERVER_DURATION,
    get_metric_by_name,
    one_call,
    recorded_calls,
)
from tests.interceptors.metrics.server_metrics_interceptor.conftest import (
    verify_metric_for_method,
)


def verify_duration_metrics(metric_reader, method_name, expect_duration):
    short_method_name = method_name.split("/")[-1]
    metric_reader.collect()
    duration_metric = get_metric_by_name(metric_reader, "rpc.server.duration")

    if duration_metric is None:
        assert (
            not expect_duration
        ), f"Expected duration metric for {method_name} but it's missing"
        return

    method_data_points = [
        dp
        for dp in duration_metric.data.data_points
        if dict(dp.attributes).get("rpc.method") == short_method_name
    ]

    if expect_duration:
        assert (
            method_data_points
        ), f"Duration metric should be present for {method_name}"
        assert method_data_points[0].sum > 0, "Duration value should be positive"
    else:
        assert not method_data_points, (
            "rpc.server.duration should not be recorded for streaming RPCs: "
            f"{method_name}"
        )


# Helper for verifying error attributes in metrics
def verify_error_attributes(
    metric_reader, method_name, status_code, expect_server_error=True
):
    short_method_name = method_name.split("/")[-1]
    metric_reader.collect()

    calls_metric = get_metric_by_name(metric_reader, RPC_SERVER_CALLS)
    assert calls_metric is not None, "Calls metric not found"

    method_data_points = [
        dp
        for dp in calls_metric.data.data_points
        if dict(dp.attributes).get("rpc.method") == short_method_name
    ]
    assert method_data_points, f"No data points for {method_name} in calls metric"

    # Verify attributes are correctly set
    attributes = dict(method_data_points[0].attributes)

    # Status code should match
    assert "rpc.grpc.status_code" in attributes, "Status code attribute missing"
    assert attributes["rpc.grpc.status_code"] == str(
        status_code.value[0]
    ), f"Expected status code {status_code}, got {attributes['rpc.grpc.status_code']}"

    # Server error flag should be set appropriately
    assert "rpc.grpc.server_error" in attributes, "Server error attribute missing"
    expected_error_value = "true" if expect_server_error else "false"
    assert (
        attributes["rpc.grpc.server_error"] == expected_error_value
    ), f"Expected {expected_error_value}, got {attributes['rpc.grpc.server_error']}"


class TestWrapDeserializer:
    @pytest.mark.asyncio
    async def test_no_deserializer_is_returned_unwrapped(
        self, interceptor, method_name
    ):
        assert (
            interceptor._wrap_deserializer(None, method_name, is_streaming=False)
            is None
        )

    @pytest.mark.asyncio
    async def test_decoded_request_is_returned_and_nothing_is_recorded(
        self, interceptor, method_name, setup_record_mocks
    ):
        mock_success, mock_error = setup_record_mocks
        deserialize = interceptor._wrap_deserializer(
            bytes.upper, method_name, is_streaming=False
        )

        result = deserialize(b"abc")

        assert (result, mock_success.called, mock_error.called) == (
            b"ABC",
            False,
            False,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "is_streaming, duration_metric",
        [(False, RPC_SERVER_DURATION), (True, RPC_SERVER_STREAM_DURATION)],
        ids=["unary-unary", "unary-stream"],
    )
    async def test_failure_records_unknown_as_a_client_fault(
        self, interceptor, meter, method_name, is_streaming, duration_metric
    ):
        _, metric_reader = meter

        def fail(_serialized):
            raise ValueError("cannot decode")

        deserialize = interceptor._wrap_deserializer(
            fail, method_name, is_streaming=is_streaming
        )
        with pytest.raises(ValueError):
            deserialize(b"x")

        # UNKNOWN is what the client receives; the undecodable bytes are the
        # client's fault, so the call is not a server error.
        assert recorded_calls(metric_reader, method_name) == one_call(
            ("2", "false"), duration_metric
        )


class TestRecordFunctions:

    @pytest.mark.asyncio
    async def test_record_success_adds_calls_and_duration(self, interceptor, meter):
        _, metric_reader = meter
        method_name = "/test.Service/SuccessTest"
        start_time = time.time() - 1  # 1 second ago

        interceptor._record_success(
            method_name, StatusCode.OK, start_time, is_streaming=False
        )

        verify_metric_for_method(metric_reader, RPC_SERVER_CALLS, method_name)
        verify_duration_metrics(metric_reader, method_name, expect_duration=True)

    @pytest.mark.asyncio
    async def test_record_success_records_streaming_lifetime_only_in_stream_duration(
        self, interceptor, meter
    ):
        _, metric_reader = meter
        method_name = "/test.Service/StreamingSuccessTest"
        start_time = time.time() - 0.5  # 0.5 seconds ago

        interceptor._record_success(
            method_name, StatusCode.OK, start_time, is_streaming=True
        )

        verify_metric_for_method(metric_reader, RPC_SERVER_CALLS, method_name)
        verify_duration_metrics(metric_reader, method_name, expect_duration=False)
        summary = recorded_calls(metric_reader, method_name)
        assert summary[RPC_SERVER_STREAM_DURATION] == 1

    @pytest.mark.asyncio
    async def test_record_error_records_streaming_lifetime_only_in_stream_duration(
        self, interceptor, meter
    ):
        _, metric_reader = meter
        method_name = "/test.Service/StreamingErrorTest"

        interceptor._record_error(
            method_name, StatusCode.INTERNAL, time.time() - 0.5, is_streaming=True
        )

        assert recorded_calls(metric_reader, method_name) == one_call(
            ("13", "true"), RPC_SERVER_STREAM_DURATION
        )

    @pytest.mark.asyncio
    async def test_record_error_sets_error_attribute(self, interceptor, meter):
        _, metric_reader = meter
        method_name = "/test.Service/ErrorTest"
        start_time = time.time() - 0.1

        interceptor._record_error(
            method_name, StatusCode.INTERNAL, start_time, is_streaming=False
        )

        # Use the helper to verify error attributes
        verify_error_attributes(
            metric_reader, method_name, StatusCode.INTERNAL, expect_server_error=True
        )

    @pytest.mark.asyncio
    async def test_record_error_sets_status_code(self, interceptor, meter):
        _, metric_reader = meter
        method_name = "/test.Service/InvalidArgTest"
        start_time = time.time() - 0.2

        interceptor._record_error(
            method_name, StatusCode.INVALID_ARGUMENT, start_time, is_streaming=False
        )

        verify_error_attributes(
            metric_reader,
            method_name,
            StatusCode.INVALID_ARGUMENT,
            expect_server_error=False,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status_code, server_error, labels",
        [
            (StatusCode.INVALID_ARGUMENT, True, ("3", "true")),
            (StatusCode.UNKNOWN, False, ("2", "false")),
        ],
        ids=["true-over-client-error", "false-over-unknown"],
    )
    async def test_record_error_server_error_overrides_the_status_derived_label(
        self, interceptor, meter, method_name, status_code, server_error, labels
    ):
        _, metric_reader = meter

        # Each override is the opposite of what the status code alone derives.
        interceptor._record_error(
            method_name, status_code, time.time() - 0.1, server_error=server_error
        )

        assert recorded_calls(metric_reader, method_name) == one_call(
            labels, RPC_SERVER_DURATION
        )


class TestHandleRpcError:

    @pytest.mark.asyncio
    async def test_handle_cancelled_error_as_success(self, interceptor, mocker):
        mock_record_success = mocker.patch.object(interceptor, "_record_success")
        mock_record_error = mocker.patch.object(interceptor, "_record_error")

        error = MagicMock(spec=AioRpcError)
        error.code.return_value = StatusCode.CANCELLED

        method_name = "/test.Service/CancelledTest"
        start_time = time.time() - 0.5

        interceptor._handle_rpc_error(
            error=error,
            method_name=method_name,
            start_time=start_time,
            is_streaming=False,
        )

        mock_record_success.assert_called_with(
            method_name, StatusCode.CANCELLED, start_time, False
        )
        mock_record_error.assert_not_called()

    @pytest.mark.asyncio
    async def test_handles_rpc_errors_as_error(self, interceptor, mocker):
        mock_record_success = mocker.patch.object(interceptor, "_record_success")
        mock_record_error = mocker.patch.object(interceptor, "_record_error")

        error = MagicMock(spec=AioRpcError)
        error.code.return_value = StatusCode.INTERNAL

        method_name = "/test.Service/ErrorTest"
        start_time = time.time() - 0.5

        interceptor._handle_rpc_error(
            error=error,
            method_name=method_name,
            start_time=start_time,
            is_streaming=False,
        )

        mock_record_error.assert_called_with(
            method_name, StatusCode.INTERNAL, start_time, False
        )
        mock_record_success.assert_not_called()

    @pytest.mark.asyncio
    async def test_streaming_metrics_recorded(self, interceptor, mocker):
        mock_record_error = mocker.patch.object(interceptor, "_record_error")

        mock_requests_per_rpc = mocker.patch.object(interceptor, "requests_per_rpc")
        mock_responses_per_rpc = mocker.patch.object(interceptor, "responses_per_rpc")

        error = MagicMock(spec=AioRpcError)
        error.code.return_value = StatusCode.DEADLINE_EXCEEDED

        method_name = "/test.Service/StreamingErrorTest"
        start_time = time.time() - 0.5

        interceptor._handle_rpc_error(
            error=error,
            method_name=method_name,
            start_time=start_time,
            is_streaming=True,
            request_count=3,
            response_count=2,
        )

        mock_requests_per_rpc.record.assert_called_with(3, ANY)
        mock_responses_per_rpc.record.assert_called_with(2, ANY)

        mock_record_error.assert_called_with(
            method_name, StatusCode.DEADLINE_EXCEEDED, start_time, True
        )

    @pytest.mark.asyncio
    async def test_no_streaming_metrics_for_zero_counts(self, interceptor, mocker):
        mock_record_error = mocker.patch.object(interceptor, "_record_error")

        mock_requests_per_rpc = mocker.patch.object(interceptor, "requests_per_rpc")
        mock_responses_per_rpc = mocker.patch.object(interceptor, "responses_per_rpc")

        error = MagicMock(spec=AioRpcError)
        error.code.return_value = StatusCode.FAILED_PRECONDITION

        method_name = "/test.Service/EarlyErrorTest"
        start_time = time.time() - 0.1

        interceptor._handle_rpc_error(
            error=error,
            method_name=method_name,
            start_time=start_time,
            is_streaming=True,
            request_count=0,
            response_count=0,
        )

        mock_requests_per_rpc.record.assert_not_called()
        mock_responses_per_rpc.record.assert_not_called()

        mock_record_error.assert_called_with(
            method_name, StatusCode.FAILED_PRECONDITION, start_time, True
        )


class TestStatusAfterException:
    def test_status_set_by_an_abort_is_kept(self, interceptor, context):
        context.code.return_value = StatusCode.UNAUTHENTICATED

        status = interceptor._status_after_exception(context)

        assert status is StatusCode.UNAUTHENTICATED

    @pytest.mark.parametrize("code", [StatusCode.OK, None], ids=["ok", "unset"])
    def test_status_without_an_abort_is_unknown(self, interceptor, context, code):
        context.code.return_value = code

        assert interceptor._status_after_exception(context) is StatusCode.UNKNOWN

    def test_failing_status_read_is_unknown(self, interceptor, context):
        context.code.side_effect = RuntimeError("context is gone")

        assert interceptor._status_after_exception(context) is StatusCode.UNKNOWN
