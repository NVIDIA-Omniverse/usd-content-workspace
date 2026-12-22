# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Capacity accounting for the autoscaler.

This module is part of Autoscaler (notification_common/scaler/autoscaler.py),
which inherits AutoscalerCapacityMixin. It collects each pod's channel pool
metrics, sums them into the fleet's available capacity, and keeps the trailing
window of availability samples that the scale-down decision reads. It is a
separate module only to keep autoscaler.py readable whole; it is internal, and
Autoscaler stays the class to import.

Autoscaler.__init__ creates all the state. This mixin reads _metrics_client,
_capacity_window and _process_start_time from it, and declares them below as
annotations only so that those reads are typed.

The mixin never reads the clock. A timestamp arrives as the now parameter,
which _scaling_iteration reads once per iteration so that the window sample and
every time-based guard agree on when "now" was; autoscaler.py stays the only
one of Autoscaler's modules that calls time.time().

Records from this module log under the literal name
"notification_common.scaler.autoscaler", not under this module's __name__.
Both log formats print the logger name and operators filter the autoscaler's
lines on it, so the code that moved here from autoscaler.py keeps logging under
the name its records always carried.
"""

import asyncio
import logging
from collections import deque

from notification_common.scaler.k8s_client import PodInfo
from notification_common.scaler.metrics_client import MetricsClient, ChannelPoolMetrics
from notification_common.scaler.scaler_settings import scaler_settings

logger = logging.getLogger("notification_common.scaler.autoscaler")


class AutoscalerCapacityMixin:
    """Capacity accounting for Autoscaler; see the module docstring."""

    _metrics_client: MetricsClient
    _capacity_window: deque[tuple[float, int]]
    _process_start_time: float

    def _record_available_capacity(
        self, now: float, total_available: int
    ) -> int | None:
        """
        Record an availability sample and return the trailing window minimum.

        The minimum is used rather than an average or an EWMA because it is
        strictly conservative: it is never above the instantaneous reading, so
        smoothing can only ever suppress a scale-down the unsmoothed logic
        would have taken, never manufacture one. A timestamped window is also
        invariant to the poll cadence, which switches between the hot and cold
        intervals and would otherwise need a per-sample correction.

        Samples are recorded verbatim, including negative values. Availability
        goes negative whenever channels in use exceed the reported capacity --
        routinely under the overflow admission band, and also when a pod
        reports zero capacity while still holding channels. A negative sample
        only holds the minimum down, which suppresses scale-down, so there is
        nothing to clamp.

        :param now: The timestamp of this observation
        :param total_available: Total available slots across all pods
        :return: The minimum available capacity over the trailing window, or
            None when the window is not yet backed by observation
        """
        window = scaler_settings.scaler_scale_down_window_seconds
        cutoff = now - window

        self._capacity_window.append((now, total_available))

        # Drop a sample only once the one behind it has itself aged past the
        # cutoff. That retains the newest sample at or before the cutoff, so
        # the window stays covered edge to edge instead of starting at
        # whichever sample happens to be the oldest survivor.
        while len(self._capacity_window) >= 2 and self._capacity_window[1][0] <= cutoff:
            self._capacity_window.popleft()

        # No amnesia across a restart: until the process itself has been up for
        # a full window, it cannot have watched one, whatever its samples say.
        if now - self._process_start_time < window:
            return None

        # A startup blackout: the process is old enough, but metrics only began
        # arriving recently, so nothing observed reaches back to the cutoff.
        # This can only fire before the first straddling sample is retained --
        # once one exists the prune rule always keeps one there.
        if self._capacity_window[0][0] > cutoff:
            return None

        return min(v for _, v in self._capacity_window)

    async def _collect_metrics(self, pods: list[PodInfo]) -> list[ChannelPoolMetrics]:
        """
        Collect metrics from all pods concurrently.

        :param pods: List of pods to collect metrics from
        :return: List of successfully collected metrics
        """
        tasks = [self._metrics_client.get_pod_metrics(pod.name, pod.ip) for pod in pods]

        results = await asyncio.gather(*tasks, return_exceptions=True)

        metrics = []
        for result in results:
            if isinstance(result, ChannelPoolMetrics):
                metrics.append(result)
            elif isinstance(result, Exception):
                logger.warning(f"Error collecting metrics: {result}")

        return metrics

    @staticmethod
    def _calculate_capacity(
        metrics: list[ChannelPoolMetrics],
    ) -> tuple[int, int, int]:
        """
        Calculate the total available capacity across all pods.

        :param metrics: List of metrics from pods
        :return: Tuple of (total_available_slots, largest capacity reported by
                 any healthy reporter, max_available_on_single_pod)
        """
        if not metrics:
            return 0, 0, 0

        total_available = 0
        max_available = 0
        pod_capacity = 0
        zero_capacity_reporters = 0
        for m in metrics:
            available = m.channels_total - m.channels_in_use
            total_available += available
            max_available = max(max_available, available)
            if m.channels_total == 0:
                zero_capacity_reporters += 1
            # Take the largest capacity any pod reports rather than an
            # arbitrary reporter's. A pod that is restarting or has not built
            # its channel pool yet reports channels_total=0, and
            # such a reporter must not collapse the scale-down deadband
            # (total_available >= min_capacity + pod_capacity) down to no
            # deadband at all. During a rollout that raises per-pod capacity
            # the fleet reports a mix of old and new values; the widest pod
            # bounds what a single deletion can cost, so the max keeps the
            # deadband at least as wide as the capacity actually lost.
            pod_capacity = max(pod_capacity, m.channels_total)

        # Give the common deadband-protection event a Loki signature. A
        # still-starting or restarting pod reports channels_total=0 and is
        # discarded from pod_capacity by the max rule above; without this line
        # an operator diagnosing "why didn't it scale down during that rollout"
        # has no signal that a zero-capacity reporter was distorting capacity
        # (the permanently-unreachable pod_capacity<=0 case already WARNs in
        # _make_scaling_decision). One summary count per poll, not per pod, so
        # this is a low-frequency line with no hot-path cost.
        if zero_capacity_reporters:
            logger.info(
                f"Discarding {zero_capacity_reporters} zero-capacity "
                f"reporter(s) (channels_total=0) from pod_capacity; "
                f"pod_capacity={pod_capacity}"
            )

        return total_available, pod_capacity, max_available
