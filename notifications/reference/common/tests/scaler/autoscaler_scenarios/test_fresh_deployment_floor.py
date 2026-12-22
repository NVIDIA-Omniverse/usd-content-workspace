# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
import pytest_asyncio

from notification_common.scaler.scaler_settings import scaler_settings
from tests.scaler.scenario_harness import (
    STREAM_UNIT_POD_CAPACITY,
    LoadPoint,
    ScenarioDriver,
    TickRecord,
)
from tests.scaler.autoscaler_scenarios.conftest import (
    BASELINE_STREAMS,
    COLD_POLL,
    GATED_BOOT_VISIBLE_AFTER,
    GUARD_HORIZON,
    MIN_REPLICAS,
    STREAM_UNIT_MIN_CAPACITY,
    scale_downs,
    scale_ups,
)

# Every test here drives the async iteration seam.
pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# 8. The bidirectional replica floor end to end: a fresh deployment that
#    starts below the replica floor.
#
# The dev observation, replayed. The chart omits ``spec.replicas`` so that a
# helm upgrade cannot fight the autoscaler, which leaves Kubernetes defaulting a
# fresh Deployment to ONE pod -- below the configured floor of 3. At the
# stream-unit values (720 per pod, threshold 800) an idle single-pod fleet is
# genuinely short (712 < 800) and climbs to 2 under capacity pressure, and there
# it stopped: two pods report 1432 available, which clears the 800 threshold and
# still sits inside the 1520 scale-down deadband, so under the pre-fix rule no
# branch ever acted again and the fleet rested one pod below minReplicas.
#
# The floor is enforced only as a clamp on the way DOWN, so nothing raised it.
# This scenario drives the whole trajectory through the real _scaling_iteration
# and asserts it now converges on the floor and stays there -- and, because the
# resting point is the whole point, that it stays there past every guard that
# could otherwise be the reason nothing happened.
# ---------------------------------------------------------------------------

# Kubernetes' own default for a Deployment with no spec.replicas.
FLOOR_CLIMB_INITIAL_REPLICAS = 1

# An idle fleet: the incident's own baseline concurrency, which one pod serves
# comfortably. The climb here is therefore never demand-driven past the first
# step -- exactly the case the capacity trigger cannot reach.
FLOOR_CLIMB_DEMAND = BASELINE_STREAMS

# Long enough that every process-start-anchored guard has elapsed while the
# fleet sits at the floor, so "it held" is not just "no guard had expired yet".
FLOOR_CLIMB_RUN_SECONDS = GUARD_HORIZON + 2 * COLD_POLL


def tick_at(driver: ScenarioDriver, t: float) -> TickRecord:
    """
    The tick recorded at a scenario time.

    Scale events carry the scenario time of the tick that produced them, so
    this is how a claim about an event is grounded in what the scaler actually
    saw when it made it.

    :param driver: The driver that ran the scenario
    :param t: The scenario time, in seconds since t0
    :return: The matching tick
    """
    for record in driver.ticks:
        if record.t == t:
            return record
    raise AssertionError(f"No tick recorded at t={t:.1f}s")


@pytest_asyncio.fixture
async def floor_climb_driver(mocker, scenario) -> ScenarioDriver:
    """
    A fresh single-pod deployment, idle, at the retuned stream-unit threshold.

    The per-arm ``min_available_capacity`` override is the same idiom the
    ``replay`` fixture uses: the library default (30) is a never-hit fallback,
    and the deployed value is the chart's retuned 800. The replica floor is the
    SHIPPED default that ``scenario_settings`` already pinned.

    The new pod is visible quickly but reports on the default schedule, so the
    starting-pods gate is live throughout the climb -- as it is in production,
    and as the incident's own boot profile showed.
    """
    mocker.patch.object(
        scaler_settings, "scaler_min_available_capacity", STREAM_UNIT_MIN_CAPACITY
    )
    driver = scenario(
        pod_capacity=STREAM_UNIT_POD_CAPACITY,
        load=[LoadPoint(0, FLOOR_CLIMB_DEMAND)],
        initial_replicas=FLOOR_CLIMB_INITIAL_REPLICAS,
        visible_after=GATED_BOOT_VISIBLE_AFTER,
    )

    await driver.run_until(FLOOR_CLIMB_RUN_SECONDS)
    return driver


class TestFreshDeploymentClimbsToTheReplicaFloor:
    """
    The below-floor recovery trajectory: 1 -> 2 -> 3, then rest.

    The consistency the fix has to produce across the whole range is asserted
    here in the only form that proves it end to end -- a fleet that starts at 1
    and is left alone once it reaches 3, having passed through the exact state
    (2 replicas, idle) the pre-fix rule got stuck in.
    """

    async def test_the_fleet_reaches_the_floor(self, floor_climb_driver):
        assert floor_climb_driver.ticks[-1].replicas == MIN_REPLICAS

    async def test_it_climbs_one_pod_at_a_time(self, floor_climb_driver):
        assert [event.to_replicas for event in scale_ups(floor_climb_driver)] == [
            FLOOR_CLIMB_INITIAL_REPLICAS + 1,
            MIN_REPLICAS,
        ]

    async def test_it_never_hands_a_pod_back(self, floor_climb_driver):
        assert scale_downs(floor_climb_driver) == []

    async def test_the_step_off_two_was_not_bought_by_capacity_pressure(
        self, floor_climb_driver
    ):
        # Non-vacuity, first half: the deciding tick was NOT short of capacity,
        # so the capacity trigger cannot be what added the third pod. Without
        # this the scenario would pass on a fleet that simply grew under load.
        step = scale_ups(floor_climb_driver)[1]

        assert not tick_at(floor_climb_driver, step.t).below_min_capacity

    async def test_the_step_off_two_was_not_scale_down_eligible_either(
        self, floor_climb_driver
    ):
        # Non-vacuity, second half: that same tick was inside the scale-down
        # deadband too, which is precisely the state the pre-fix rule rested in
        # -- neither branch could act, so the fleet stayed one pod below the
        # floor indefinitely.
        step = scale_ups(floor_climb_driver)[1]

        assert not tick_at(floor_climb_driver, step.t).unsmoothed_scale_down_eligible

    async def test_it_holds_at_the_floor_past_every_guard(self, floor_climb_driver):
        settled = [
            record for record in floor_climb_driver.ticks if record.t >= GUARD_HORIZON
        ]

        assert settled and all(record.replicas == MIN_REPLICAS for record in settled)

    async def test_the_min_replicas_clamp_is_what_held_the_tail(
        self, floor_climb_driver
    ):
        # Non-vacuity for the tail: once the fleet is at 3 the idle load leaves
        # it comfortably past the scale-down deadband, and by then every
        # process-start-anchored guard has elapsed -- so the clamp really is
        # the only thing still refusing to shrink it.
        settled = [
            record for record in floor_climb_driver.ticks if record.t >= GUARD_HORIZON
        ]

        assert all(record.unsmoothed_scale_down_eligible for record in settled)
