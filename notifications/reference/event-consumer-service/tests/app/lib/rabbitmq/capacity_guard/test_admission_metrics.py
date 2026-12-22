# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from app.lib.observability.admission_metrics import admission_metrics
from tests.app.lib.rabbitmq.capacity_guard.samples import (
    BINDING_STREAM_CAP,
    MAX_STREAMS_AT_LIMIT_1,
    MAX_STREAMS_AT_LIMIT_8,
    NON_DURABLE,
    SHED_BAND_STREAM_CAP,
    SHED_THRESHOLD_IN_BAND,
    with_pool_state,
)

# --- Admission telemetry wiring (Epic 7 / b.3c9) -----------------------------
#
# The guard records one admission-counter increment per admission DECISION,
# beside the same branch that emits the operator log line: a shed on each
# refusal (labelled with the decision's ``reason`` and, for the class-aware
# shed, the stream ``class``) and an admitted on the success path (labelled by
# class). The counter arithmetic and its gating on ``metrics_enabled`` belong to
# ``AdmissionMetrics``'s own unit tests
# (``tests/app/lib/observability/test_admission_metrics.py``); everything below
# pins only that the GUARD calls the right method, at the right site, with the
# right labels -- and that it calls exactly one of them per decision.
#
# The two methods are spied through the module-level ``admission_metrics``
# singleton the guard imports, so a call the guard makes is seen here. The log
# fingerprints beside these calls are pinned unchanged by
# ``TestHasCapacityExhaustionLog``, ``TestShedLogsDistinctlyFromTheCap``, and
# the cap/fallback log tests in the sibling modules -- those assert the emitted
# record list whole and would fail if a metrics call ever leaked a log line, so
# recording adds telemetry without touching the operator-facing text.


@pytest.fixture
def admission_spy(mocker):
    """
    Spy on the guard's admission counters through the shared singleton.

    :returns: ``(record_admitted_mock, record_shed_mock)``.
    """
    admitted = mocker.patch.object(admission_metrics, "record_admitted")
    shed = mocker.patch.object(admission_metrics, "record_shed")
    return admitted, shed


class TestAdmissionMetricsShedWiring:
    """Each non-durable refusal records exactly one shed with its own reason."""

    def test_memory_cap_refusal_records_a_memory_cap_shed(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        admission_spy,
    ):
        admitted, shed = admission_spy
        set_stream_cap(BINDING_STREAM_CAP)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=BINDING_STREAM_CAP
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        guard.has_capacity()

        shed.assert_called_once_with(reason="memory_cap")
        admitted.assert_not_called()

    def test_pool_exhausted_fallback_records_a_pool_exhausted_shed(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        no_stream_memory_cap,
        admission_spy,
    ):
        # Under the incomputable-cap fallback the pool bound is the hard bound;
        # a refusal there is a pool-exhaustion shed, class-blind.
        admitted, shed = admission_spy
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=MAX_STREAMS_AT_LIMIT_8
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        guard.has_capacity()

        shed.assert_called_once_with(reason="pool_exhausted")
        admitted.assert_not_called()

    def test_class_shed_records_a_shed_threshold_re_routable_shed(
        self,
        guard,
        mock_connector,
        make_pool_stats_by_pool,
        set_stream_cap,
        set_shed_threshold,
        admission_spy,
    ):
        admitted, shed = admission_spy
        set_stream_cap(SHED_BAND_STREAM_CAP)
        set_shed_threshold(SHED_THRESHOLD_IN_BAND)
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=SHED_THRESHOLD_IN_BAND
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        guard.has_capacity(re_routable=True)

        shed.assert_called_once_with(
            reason="shed_threshold", stream_class="re_routable"
        )
        admitted.assert_not_called()

    def test_draining_refusal_records_a_draining_shed(
        self, guard, mock_connector, make_pool_stats_by_pool, admission_spy
    ):
        admitted, shed = admission_spy
        mock_connector.draining = True
        stats = make_pool_stats_by_pool(
            non_durable_client_limit=8, non_durable_clients=0
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        guard.has_capacity()

        shed.assert_called_once_with(reason="draining")
        admitted.assert_not_called()


class TestAdmissionMetricsAdmittedWiring:
    """The non-durable success path records one admitted, labelled by class."""

    def test_admits_a_re_routable_stream_as_re_routable(
        self, guard, mock_connector, pool_stats_by_pool, admission_spy
    ):
        admitted, shed = admission_spy
        mock_connector.pool_stats_by_pool.return_value = pool_stats_by_pool

        guard.has_capacity(re_routable=True)

        admitted.assert_called_once_with(True)
        shed.assert_not_called()

    def test_admits_an_unclassified_stream_as_pinned(
        self, guard, mock_connector, pool_stats_by_pool, admission_spy
    ):
        # A bare call defaults to pinned, so the class label follows the guard's
        # own default rather than being asserted independently of it.
        admitted, shed = admission_spy
        mock_connector.pool_stats_by_pool.return_value = pool_stats_by_pool

        guard.has_capacity()

        admitted.assert_called_once_with(False)
        shed.assert_not_called()

    def test_one_stream_open_records_exactly_one_admission(
        self, guard, mock_connector, pool_stats_by_pool, admission_spy
    ):
        # ``raise_if_at_capacity`` is the once-per-stream-open entry point and
        # calls ``has_capacity`` once, so a single stream open increments the
        # counter exactly once -- nothing rides the per-message path.
        admitted, shed = admission_spy
        mock_connector.pool_stats_by_pool.return_value = pool_stats_by_pool

        guard.raise_if_at_capacity()

        assert admitted.call_count == 1
        shed.assert_not_called()


class TestAdmissionMetricsScope:
    """Admission counters are non-durable-only and never fire before the tiers."""

    def test_durable_admission_records_no_admission_metric(
        self, guard, mock_connector, pool_stats_by_pool, admission_spy
    ):
        admitted, shed = admission_spy
        mock_connector.pool_stats_by_pool.return_value = pool_stats_by_pool

        guard.has_capacity(durable_pool=True)

        admitted.assert_not_called()
        shed.assert_not_called()

    def test_durable_refusal_records_no_admission_metric(
        self, guard, mock_connector, make_pool_stats_by_pool, admission_spy
    ):
        admitted, shed = admission_spy
        stats = make_pool_stats_by_pool(
            non_durable_clients=0, durable_clients=MAX_STREAMS_AT_LIMIT_1
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        guard.has_capacity(durable_pool=True)

        admitted.assert_not_called()
        shed.assert_not_called()

    def test_lifecycle_refusal_records_no_admission_metric(
        self, guard, mock_connector, make_pool_stats_by_pool, admission_spy
    ):
        # A pool that fails the lifecycle checks is refused ahead of the
        # admission tiers, so neither counter fires -- the counters live only in
        # the tier logic they instrument.
        admitted, shed = admission_spy
        stats = with_pool_state(
            make_pool_stats_by_pool(), NON_DURABLE, "not-initialized"
        )
        mock_connector.pool_stats_by_pool.return_value = stats

        guard.has_capacity()

        admitted.assert_not_called()
        shed.assert_not_called()
