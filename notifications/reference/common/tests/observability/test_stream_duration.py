# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from notification_common.observability.stream_duration import (
    STREAM_DURATION_BUCKETS_S,
    create_stream_duration_histogram,
)

NAME = "test.stream.duration"
DESCRIPTION = "Lifetime of test streams."

# The 240-minute ingress cap that consuming services put on stream routes.
INGRESS_STREAM_CAP_S = 14400


@pytest.fixture
def record_stream_lifetime():
    """
    Record one lifetime in a histogram built by the factory, on a real SDK
    meter provider with no View, and return the exported metric.
    """
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])

    def _record(seconds):
        meter = provider.get_meter("test")
        create_stream_duration_histogram(meter, NAME, DESCRIPTION).record(seconds)
        (resource_metrics,) = reader.get_metrics_data().resource_metrics
        (scope_metrics,) = resource_metrics.scope_metrics
        (metric,) = scope_metrics.metrics
        return metric

    yield _record
    provider.shutdown()


class TestCreateStreamDurationHistogram:
    def test_has_the_given_name_and_description_in_seconds(
        self, record_stream_lifetime
    ):
        metric = record_stream_lifetime(1.0)

        assert (metric.name, metric.description, metric.unit) == (
            NAME,
            DESCRIPTION,
            "s",
        )

    def test_uses_the_stream_lifetime_buckets(self, record_stream_lifetime):
        (point,) = record_stream_lifetime(1.0).data.data_points

        assert tuple(point.explicit_bounds) == STREAM_DURATION_BUCKETS_S

    def test_lifetime_at_the_ingress_cap_lands_in_a_finite_bucket(
        self, record_stream_lifetime
    ):
        (point,) = record_stream_lifetime(INGRESS_STREAM_CAP_S).data.data_points

        assert (
            point.bucket_counts[STREAM_DURATION_BUCKETS_S.index(INGRESS_STREAM_CAP_S)],
            point.bucket_counts[-1],
        ) == (1, 0)
