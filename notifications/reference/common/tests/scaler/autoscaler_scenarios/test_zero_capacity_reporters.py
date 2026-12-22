# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
import pytest_asyncio

from notification_common.scaler.scaler_settings import scaler_settings
from tests.scaler.scenario_harness import (
    CHANNEL_UNIT_POD_CAPACITY,
    STREAM_UNIT_POD_CAPACITY,
    LoadPoint,
    ScenarioDriver,
)
from tests.scaler.autoscaler_scenarios.conftest import (
    COLD_POLL,
    DOWN_COOLDOWN,
    GUARD_HORIZON,
    MIN_CAPACITY,
    MIN_REPLICAS,
    events_in,
)

# Every test here drives the async iteration seam.
pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# 4. The healthy-reporter rule end to end: a reporter that is not the widest
#    must not price the deadband. The direct-argument unit twin lives in
#    tests/scaler/autoscaler/test_capacity.py.
# ---------------------------------------------------------------------------

# The narrow reporter's capacity: an old-image pod mid-rollout, publishing the
# channel-unit value while the rest of the fleet publishes the stream-unit one.
NARROW_POD_CAPACITY = CHANNEL_UNIT_POD_CAPACITY

# Pod 1 is created first, so it reports at metrics index 0 -- where the old
# rule read the fleet's pod capacity from.
INDEX_ZERO_POD = 1

# Clear of both replica guards, so neither the floor nor the ceiling can be
# the reason a deletion did or did not happen.
REPORTER_FLEET_REPLICAS = MIN_REPLICAS + 1

# Availability placed squarely between the two deadbands: above the old
# metrics[0] one (min + the index-0 reporter's capacity), which would have
# scaled down, and below the landed one (min + the widest reporter's
# capacity), which does not.
NARROW_TARGET_AVAILABLE = (
    (MIN_CAPACITY + NARROW_POD_CAPACITY) + (MIN_CAPACITY + STREAM_UNIT_POD_CAPACITY)
) // 2

# The narrow pod is pinned full, so the whole demand rides the wide pods and
# the fleet's availability is entirely theirs.
NARROW_WIDE_PODS = REPORTER_FLEET_REPLICAS - 1
NARROW_DEMAND = NARROW_WIDE_PODS * STREAM_UNIT_POD_CAPACITY - NARROW_TARGET_AVAILABLE

# Long enough that every process-start-anchored guard has elapsed and the
# decision is down to the deadband alone.
REPORTER_RUN_SECONDS = GUARD_HORIZON + 2 * COLD_POLL

# When the zero-capacity reporter appears. Before the scale-down cooldown
# elapses, because a terminating pod removes a full pod-step of capacity: the
# fleet has to sit one step ABOVE the discriminating band beforehand, and a
# fleet left there past the cooldown would legitimately shed a pod first.
ZERO_REPORTER_MARKED_AT = DOWN_COOLDOWN / 2

# Post-termination availability, mid-band: at or above the minimum (so the
# scale-UP branch does not claim the decision) and below the landed deadband.
ZERO_REPORTER_ARMS = [CHANNEL_UNIT_POD_CAPACITY, STREAM_UNIT_POD_CAPACITY]
ZERO_REPORTER_ARM_IDS = ["channel-unit-capacity", "stream-unit-capacity"]


def zero_reporter_demand(pod_capacity: int) -> int:
    """
    Demand that lands the surviving fleet inside the discriminating band.

    :param pod_capacity: The per-pod capacity of the healthy reporters
    :return: The fleet-wide demand to hold
    """
    survivors = (REPORTER_FLEET_REPLICAS - 1) * pod_capacity
    return survivors - MIN_CAPACITY - pod_capacity // 2


@pytest_asyncio.fixture
async def narrow_reporter_driver(scenario) -> ScenarioDriver:
    """A mid-rollout fleet: one narrow reporter at index 0, the rest wide."""
    driver = scenario(
        pod_capacity=STREAM_UNIT_POD_CAPACITY,
        load=[LoadPoint(0, NARROW_DEMAND)],
        initial_replicas=REPORTER_FLEET_REPLICAS,
    )
    driver.pin_pod_capacity(INDEX_ZERO_POD, NARROW_POD_CAPACITY)
    driver.pin_pod_load(INDEX_ZERO_POD, NARROW_POD_CAPACITY)

    await driver.run_until(REPORTER_RUN_SECONDS)
    return driver


@pytest_asyncio.fixture
async def zero_reporter_driver(request, scenario) -> ScenarioDriver:
    """A steady fleet that acquires a terminating, zero-capacity reporter."""
    pod_capacity = request.param
    driver = scenario(
        pod_capacity=pod_capacity,
        load=[LoadPoint(0, zero_reporter_demand(pod_capacity))],
        initial_replicas=REPORTER_FLEET_REPLICAS,
    )

    await driver.run_until(ZERO_REPORTER_MARKED_AT)
    driver.mark_terminating(pod_index=INDEX_ZERO_POD, channels_in_use=0, first=True)
    await driver.run_until(REPORTER_RUN_SECONDS)
    return driver


class TestNarrowestReporterAtIndexZeroScenario:
    """
    The discriminating half of the healthy-reporter rule, end to end.

    It rides a NON-ZERO narrow reporter deliberately. Reverting the source to
    the old ``metrics[0]`` rule with a zero-capacity reporter present yields
    ``pod_capacity == 0``, which the "capacity unknown" suppression guard
    catches on its own, so a zero-reporter scenario cannot tell the two rules
    apart. A narrow but healthy reporter can: the old rule prices a deletion
    at 80 and the landed one at 720.
    """

    async def test_no_scale_down_with_a_narrow_reporter_at_index_zero(
        self, narrow_reporter_driver
    ):
        assert narrow_reporter_driver.scale_events == ()

    async def test_the_narrow_reporter_really_is_at_index_zero(
        self, narrow_reporter_driver
    ):
        settled = narrow_reporter_driver.ticks[-1]

        assert settled.metrics[0].channels_total == NARROW_POD_CAPACITY

    async def test_the_old_index_zero_deadband_would_have_been_cleared(
        self, narrow_reporter_driver
    ):
        # Computed from the tick's own recorded values, not restated from the
        # source: this is what the legacy rule would have compared.
        settled = narrow_reporter_driver.ticks[-1]

        assert (
            settled.total_available
            >= scaler_settings.scaler_min_available_capacity
            + settled.metrics[0].channels_total
        )

    async def test_the_landed_widest_reporter_deadband_was_not_cleared(
        self, narrow_reporter_driver
    ):
        settled = narrow_reporter_driver.ticks[-1]

        assert (
            settled.total_available
            < scaler_settings.scaler_min_available_capacity
            + settled.pod_capacity_reported
        )

    async def test_the_window_cannot_be_the_reason(self, narrow_reporter_driver):
        # The load is constant, so the trailing minimum equals the
        # instantaneous reading and smoothing has nothing to suppress. Read
        # back off the tick rather than taken on faith.
        settled = narrow_reporter_driver.ticks[-1]

        assert settled.windowed_available == settled.total_available

    async def test_the_run_outlasted_every_process_start_anchored_guard(
        self, narrow_reporter_driver
    ):
        assert narrow_reporter_driver.ticks[-1].t >= GUARD_HORIZON


@pytest.mark.parametrize(
    "zero_reporter_driver",
    ZERO_REPORTER_ARMS,
    ids=ZERO_REPORTER_ARM_IDS,
    indirect=True,
)
class TestZeroCapacityReporterScenario:
    """
    The healthy-reporter rule's combined-safety half: a terminating pod at
    metrics index 0.

    A pod that is terminating, restarting, or has not built its pool yet
    reports ``channels_total=0``. Sorted first, it is exactly what the old
    rule read the fleet's pod capacity from.
    """

    async def test_no_scale_down_once_the_zero_reporter_appears(
        self, zero_reporter_driver
    ):
        assert (
            events_in(
                zero_reporter_driver, ZERO_REPORTER_MARKED_AT, REPORTER_RUN_SECONDS
            )
            == []
        )

    async def test_no_scale_down_at_all(self, zero_reporter_driver):
        assert zero_reporter_driver.scale_events == ()

    async def test_the_zero_reporter_really_is_at_index_zero(
        self, zero_reporter_driver
    ):
        settled = zero_reporter_driver.ticks[-1]

        assert settled.metrics[0].channels_total == 0

    async def test_the_old_index_zero_deadband_would_have_been_cleared(
        self, zero_reporter_driver
    ):
        settled = zero_reporter_driver.ticks[-1]

        assert (
            settled.total_available
            >= scaler_settings.scaler_min_available_capacity
            + settled.metrics[0].channels_total
        )

    async def test_the_landed_widest_reporter_deadband_was_not_cleared(
        self, zero_reporter_driver
    ):
        settled = zero_reporter_driver.ticks[-1]

        assert (
            settled.total_available
            < scaler_settings.scaler_min_available_capacity
            + settled.pod_capacity_reported
        )

    async def test_the_window_cannot_be_the_reason(self, zero_reporter_driver):
        settled = zero_reporter_driver.ticks[-1]

        assert settled.windowed_available == settled.total_available


@pytest.mark.parametrize("pod_capacity", ZERO_REPORTER_ARMS, ids=ZERO_REPORTER_ARM_IDS)
class TestHealthyFleetStillScalesDown:
    """
    The positive twin for both reporter scenarios.

    Without the odd reporter, and with availability past the landed deadband,
    the same warmed fleet does give a pod back. Without this the negative
    halves prove nothing.

    It runs its OWN scenario at each reporter arm's capacity rather than
    requesting ``zero_reporter_driver``: the only thing it ever took from that
    fixture was the arm's per-pod capacity, which is the parameter itself, so
    riding it just paid for a full terminating-reporter replay per arm and
    threw the result away.
    """

    async def test_a_warmed_fleet_scales_down_when_the_deadband_is_cleared(
        self, pod_capacity, scenario
    ):
        # One clear pod-step above the deadband, on an untouched fleet.
        demand = REPORTER_FLEET_REPLICAS * pod_capacity - 2 * (
            MIN_CAPACITY + pod_capacity
        )
        healthy = scenario(
            pod_capacity=pod_capacity,
            load=[LoadPoint(0, demand)],
            initial_replicas=REPORTER_FLEET_REPLICAS,
        )

        await healthy.run_until(REPORTER_RUN_SECONDS)

        assert [event.direction for event in healthy.scale_events] == ["down"]
