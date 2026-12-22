# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.scaler import autoscaler as autoscaler_module
from notification_common.scaler.autoscaler import Autoscaler
from tests.scaler.autoscaler.conftest import (
    DEFAULT_POD_CAPACITY,
    make_metrics,
    make_pod_info,
)


class TestCalculateCapacity:
    def test_calculates_total_available_and_pod_capacity(self):
        # 3 pods, each with a capacity of 100, using 50, 80, 30 respectively
        metrics = [make_metrics(1, 50), make_metrics(2, 80), make_metrics(3, 30)]

        total_available, pod_capacity, max_available = Autoscaler._calculate_capacity(
            metrics
        )

        # Available: (100-50) + (100-80) + (100-30) = 50 + 20 + 70 = 140
        assert total_available == 140
        assert pod_capacity == DEFAULT_POD_CAPACITY
        # Pod-3 has the most available (70)
        assert max_available == 70

    def test_returns_zero_for_empty_list(self):
        total_available, pod_capacity, max_available = Autoscaler._calculate_capacity(
            []
        )

        assert total_available == 0
        assert pod_capacity == 0
        assert max_available == 0

    def test_handles_single_pod(self):
        metrics = [make_metrics(1, 75)]

        total_available, pod_capacity, max_available = Autoscaler._calculate_capacity(
            metrics
        )

        assert total_available == 25  # 100 - 75
        assert pod_capacity == DEFAULT_POD_CAPACITY
        assert max_available == 25

    def test_handles_fully_utilized_pods(self):
        metrics = [make_metrics(1, 100), make_metrics(2, 100)]

        total_available, pod_capacity, max_available = Autoscaler._calculate_capacity(
            metrics
        )

        assert total_available == 0
        assert pod_capacity == DEFAULT_POD_CAPACITY
        assert max_available == 0


class TestCalculateCapacityHealthyReporter:
    """
    Pins the landed healthy-reporter rule.

    The rule is ``pod_capacity = max(m.channels_total for m in metrics)`` --
    the largest capacity ANY reporter publishes, taken over ALL reporters with
    no zero-filter and an accumulator that starts at 0. A pod that is
    terminating, restarting, or has not built its channel pool yet publishes
    ``channels_total=0``; under the previous ``metrics[0]`` rule such a
    reporter collapsed the scale-down deadband
    (``total_available >= min_capacity + pod_capacity``) to no deadband at all
    whenever it happened to sort first.
    """

    @pytest.mark.parametrize(
        "position,metrics",
        [
            (
                "first",
                [make_metrics(1, 0, 0), make_metrics(2, 50), make_metrics(3, 30)],
            ),
            (
                "middle",
                [make_metrics(1, 50), make_metrics(2, 0, 0), make_metrics(3, 30)],
            ),
            (
                "last",
                [make_metrics(1, 50), make_metrics(2, 30), make_metrics(3, 0, 0)],
            ),
        ],
    )
    def test_zero_capacity_reporter_does_not_lower_pod_capacity(
        self, position, metrics
    ):
        _, pod_capacity, _ = Autoscaler._calculate_capacity(metrics)

        assert pod_capacity == DEFAULT_POD_CAPACITY

    def test_two_zero_capacity_reporters_do_not_lower_pod_capacity(self):
        metrics = [make_metrics(1, 0, 0), make_metrics(2, 50), make_metrics(3, 0, 0)]

        _, pod_capacity, _ = Autoscaler._calculate_capacity(metrics)

        assert pod_capacity == DEFAULT_POD_CAPACITY

    def test_all_zero_capacity_reporters_return_zero_capacity(self):
        # A whole-fleet rollout, or every pod answering without the
        # channels_total key, yields an all-zero list. The max-over-all rule
        # returns 0 here; a filter-then-max rule would raise ValueError out of
        # an empty sequence, which _main_loop's broad except would swallow into
        # a silently non-scaling scaler.
        metrics = [make_metrics(1, 0, 0), make_metrics(2, 0, 0)]

        assert Autoscaler._calculate_capacity(metrics) == (0, 0, 0)

    def test_sole_zero_capacity_reporter_returns_zero_capacity(self):
        # The last pod standing, terminating: no usable capacity anywhere.
        metrics = [make_metrics(1, 0, 0)]

        assert Autoscaler._calculate_capacity(metrics) == (0, 0, 0)

    @pytest.mark.parametrize(
        "order,metrics",
        [
            ("ascending", [make_metrics(1, 0, 80), make_metrics(2, 0, 720)]),
            ("descending", [make_metrics(1, 0, 720), make_metrics(2, 0, 80)]),
        ],
    )
    def test_disagreeing_reporters_yield_the_widest_capacity(self, order, metrics):
        # Mid-rollout the fleet reports a mix of old and new per-pod capacities.
        # The widest pod bounds what a single deletion can cost, so max keeps
        # the deadband at least as wide as the capacity actually lost -- and,
        # unlike a positional rule, gives the same answer whichever order the
        # Kubernetes API happens to list the pods in.
        _, pod_capacity, _ = Autoscaler._calculate_capacity(metrics)

        assert pod_capacity == 720

    def test_zero_capacity_reporter_still_subtracts_its_in_use_channels(self):
        # A reporter excluded from pod_capacity by the max is NOT excluded from
        # the total: its channels_total - channels_in_use is negative and is
        # summed in as-is. That errs toward a smaller total_available, i.e.
        # away from scaling down, so it is pinned as landed rather than clamped.
        metrics = [make_metrics(1, 10, 0), make_metrics(2, 50)]

        total_available, _, _ = Autoscaler._calculate_capacity(metrics)

        assert total_available == 40  # (0 - 10) + (100 - 50)

    def test_zero_capacity_reporter_never_wins_max_available(self):
        # max_available accumulates from 0, so a negative per-pod availability
        # can never become the reported maximum.
        metrics = [make_metrics(1, 10, 0), make_metrics(2, 50)]

        _, _, max_available = Autoscaler._calculate_capacity(metrics)

        assert max_available == 50


class TestCalculateCapacityZeroReporterLog:
    """
    The one-per-poll INFO signature for the deadband-protection event.

    A terminating or still-starting pod reports ``channels_total=0`` and is
    discarded from ``pod_capacity`` by the max rule. Without a log line an
    operator diagnosing "why didn't it scale down during that rollout" has no
    signal that a zero-capacity reporter was distorting capacity. The line is
    emitted once per poll with the reporter COUNT, not once per pod, so it stays
    a low-frequency INFO signature; its level is the contract, because
    production runs above DEBUG.
    """

    def _discarding_records(self, logs):
        return [
            (record.levelname, record.message)
            for record in logs.records
            if record.name == autoscaler_module.logger.name
            and record.message.startswith("Discarding")
        ]

    def test_emits_one_info_line_when_a_zero_capacity_reporter_is_discarded(
        self, autoscaler_info_logs
    ):
        # One zero reporter alongside a healthy 100-capacity pod: pod_capacity
        # resolves to 100 and the line names both the count and that resolved
        # capacity.
        autoscaler_info_logs.clear()

        Autoscaler._calculate_capacity([make_metrics(1, 0, 0), make_metrics(2, 50)])

        assert self._discarding_records(autoscaler_info_logs) == [
            (
                "INFO",
                "Discarding 1 zero-capacity reporter(s) (channels_total=0) "
                "from pod_capacity; pod_capacity=100",
            )
        ]

    def test_the_line_counts_every_zero_capacity_reporter(self, autoscaler_info_logs):
        # Two zero reporters and one healthy pod: the count is 2 and the
        # resolved pod_capacity is still the healthy pod's 100.
        autoscaler_info_logs.clear()

        Autoscaler._calculate_capacity(
            [make_metrics(1, 0, 0), make_metrics(2, 50), make_metrics(3, 0, 0)]
        )

        assert self._discarding_records(autoscaler_info_logs) == [
            (
                "INFO",
                "Discarding 2 zero-capacity reporter(s) (channels_total=0) "
                "from pod_capacity; pod_capacity=100",
            )
        ]

    def test_does_not_emit_when_no_reporter_has_zero_capacity(
        self, autoscaler_info_logs
    ):
        # Every pod reports real capacity, so the deadband is never distorted
        # and the signature must stay silent -- a per-poll line that fired on
        # healthy fleets would be noise.
        autoscaler_info_logs.clear()

        Autoscaler._calculate_capacity([make_metrics(1, 50), make_metrics(2, 30)])

        assert self._discarding_records(autoscaler_info_logs) == []


@pytest.mark.asyncio
class TestCollectMetrics:
    async def test_collects_metrics_from_all_pods(
        self, autoscaler, mocker, cleanup_autoscaler
    ):
        pods = [make_pod_info(1), make_pod_info(2)]
        mock_metrics = [make_metrics(1, 50), make_metrics(2, 60)]

        mocker.patch.object(
            autoscaler._metrics_client,
            "get_pod_metrics",
            side_effect=mock_metrics,
        )

        result = await autoscaler._collect_metrics(pods)

        assert len(result) == 2
        assert result[0].channels_in_use == 50
        assert result[1].channels_in_use == 60

    async def test_filters_out_failed_metrics(
        self, autoscaler, mocker, cleanup_autoscaler
    ):
        pods = [make_pod_info(1), make_pod_info(2)]
        mock_metrics = [make_metrics(1, 50), None]  # Failed to get metrics from pod-2

        mocker.patch.object(
            autoscaler._metrics_client,
            "get_pod_metrics",
            side_effect=mock_metrics,
        )

        result = await autoscaler._collect_metrics(pods)

        assert len(result) == 1
        assert result[0].pod_name == "pod-1"
