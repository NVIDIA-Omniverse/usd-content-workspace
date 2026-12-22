# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import ANY
import time

from grpc import StatusCode

from notification_common.interceptors.metrics.server_metrics_interceptor import (
    RPC_SERVER_ACTIVE_REQUESTS,
    RPC_SERVER_ACTIVE_METHODS,
    RPC_SERVER_ACTIVE_RESPONSES,
)

# Import the mock classes and metric helpers from the conftest
from tests.interceptors.metrics.conftest import get_metric_by_name


def assert_success_recorded(
    mock_success, mock_error, method_name, status_code, is_streaming=False
):
    mock_success.assert_called_once_with(
        method_name, status_code, ANY, is_streaming=is_streaming
    )
    mock_error.assert_not_called()


def assert_error_recorded(mock_success, mock_error, method_name, is_streaming=False):
    mock_success.assert_not_called()
    mock_error.assert_called_once_with(
        method_name, StatusCode.UNKNOWN, ANY, is_streaming=is_streaming
    )


def verify_metric_for_method(
    metric_reader, metric_name, method_name, expected_value=None
):
    metric_reader.collect()
    metric = get_metric_by_name(metric_reader, metric_name)
    assert metric is not None, f"Metric {metric_name} not found"

    short_method_name = method_name.split("/")[-1]

    method_data_points = [
        dp
        for dp in metric.data.data_points
        if dict(dp.attributes).get("rpc.method") == short_method_name
    ]
    assert method_data_points, f"No data points for {method_name} in {metric_name}"

    if expected_value is not None:
        assert any(
            dp.sum == expected_value for dp in method_data_points
        ), f"Expected value {expected_value} not found in {metric_name}"

    return method_data_points


def verify_active_metrics_zero(metric_reader, method_name):
    metric_reader.collect()

    short_method_name = method_name.split("/")[-1]
    max_retries = 3
    for _ in range(max_retries):
        all_metrics_zero = True

        for metric_name, metric_full_name in [
            ("methods", RPC_SERVER_ACTIVE_METHODS),
            ("requests", RPC_SERVER_ACTIVE_REQUESTS),
            ("responses", RPC_SERVER_ACTIVE_RESPONSES),
        ]:
            metric = get_metric_by_name(metric_reader, metric_full_name)
            if metric is None:
                continue

            method_data_points = [
                dp
                for dp in metric.data.data_points
                if dict(dp.attributes).get("rpc.method") == short_method_name
            ]

            if method_data_points and not all(
                dp.value == 0 for dp in method_data_points
            ):
                all_metrics_zero = False
                break

        if all_metrics_zero:
            return

        time.sleep(0.01)
        metric_reader.collect()

    for metric_name, metric_full_name in [
        ("methods", RPC_SERVER_ACTIVE_METHODS),
        ("requests", RPC_SERVER_ACTIVE_REQUESTS),
        ("responses", RPC_SERVER_ACTIVE_RESPONSES),
    ]:
        metric = get_metric_by_name(metric_reader, metric_full_name)
        if metric is None:
            continue

        method_data_points = [
            dp
            for dp in metric.data.data_points
            if dict(dp.attributes).get("rpc.method") == short_method_name
        ]

        if method_data_points:
            assert all(
                dp.value == 0 for dp in method_data_points
            ), f"Active {metric_name} counter not reset to zero"


def assert_active_metrics_incremented(metric_reader, method_name, metrics_to_check):

    short_method_name = method_name.split("/")[-1]
    metric_reader.collect()

    for metric_name in metrics_to_check:
        metric = get_metric_by_name(metric_reader, metric_name)
        assert metric is not None, f"Metric {metric_name} not found"

        method_data_points = [
            dp
            for dp in metric.data.data_points
            if dict(dp.attributes).get("rpc.method") == short_method_name
        ]

        assert method_data_points, f"No data points for {method_name} in {metric_name}"
        assert any(
            dp.value > 0 for dp in method_data_points
        ), f"Expected {metric_name} to be incremented"
