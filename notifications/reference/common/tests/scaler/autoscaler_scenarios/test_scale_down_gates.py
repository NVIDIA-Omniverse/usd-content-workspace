# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest
import pytest_asyncio

from notification_common.scaler.scaler_settings import scaler_settings
from tests.scaler.scenario_harness import (
    CHANNEL_UNIT_POD_CAPACITY,
    LoadPoint,
    ScenarioDriver,
)
from tests.scaler.autoscaler_scenarios.conftest import (
    COLD_POLL,
    DOWN_COOLDOWN,
    GATED_BOOT_VISIBLE_AFTER,
    MIN_CAPACITY,
    STABILIZATION,
    TROUGH_STREAMS,
    UP_COOLDOWN,
    WINDOW,
    events_in,
    ticks_in,
)

# Every test here drives the async iteration seam.
pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# 6. The starting-pods gate end to end: the fleet must not give a pod back
#    while another one is still booting.
# ---------------------------------------------------------------------------

STARTING_GATE_REPLICAS = 5

# Quiet demand: below the scale-down deadband (so nothing happens while the
# process-start cooldown runs out) and above the scale-up threshold.
STARTING_GATE_QUIET_DEMAND = (
    STARTING_GATE_REPLICAS * CHANNEL_UNIT_POD_CAPACITY - MIN_CAPACITY - 1
)

# Then a step that puts the fleet short and makes it add a pod.
STARTING_GATE_BURST_DEMAND = (
    STARTING_GATE_REPLICAS * CHANNEL_UNIT_POD_CAPACITY - MIN_CAPACITY + 1
)

# ... and, while that pod is still booting, the load collapses, stepping
# availability across the deadband in a single poll. This is the shape the
# gate exists for: a fleet whose capacity is about to jump by a full pod-step
# must not delete a pod first.
STARTING_GATE_TROUGH_DEMAND = TROUGH_STREAMS

# The burst is timed for the moment the process-start cooldown has elapsed, so
# the cooldown cannot be the reason for any refusal that follows.
STARTING_GATE_BURST_AT = DOWN_COOLDOWN
STARTING_GATE_TROUGH_AT = STARTING_GATE_BURST_AT + UP_COOLDOWN

# The booting pod's metrics endpoint answers this long after it was created,
# which is what keeps it counted as starting across the collapse.
STARTING_GATE_READY_AFTER = 30.0
STARTING_GATE_WINDOW_END = STARTING_GATE_BURST_AT + STARTING_GATE_READY_AFTER
STARTING_GATE_RUN_SECONDS = STARTING_GATE_WINDOW_END + 2 * COLD_POLL

# The twin: the pod reports the instant it becomes visible, so the fleet never
# has a starting pod at all and nothing is left to refuse the deletion.
STARTING_GATE_ARMS = [(STARTING_GATE_READY_AFTER, False), (None, True)]
STARTING_GATE_ARM_IDS = ["pod-still-starting", "no-pod-starting"]


@pytest.fixture
def undamped_settings(mocker, scenario_settings) -> None:
    """
    Leave the starting-pods gate as the only thing that can refuse.

    The trailing window and the post-scale-up stabilization window are the
    other two refusals that could produce the same "nothing happened", so both
    are switched off at their documented disabling value; the process-start
    scale-down cooldown is elapsed by simulated time instead, since it has no
    such value. Every offset in this scenario is derived from these settings.
    """
    mocker.patch.object(scaler_settings, "scaler_scale_down_window_seconds", 0)
    mocker.patch.object(
        scaler_settings, "scaler_post_scale_up_stabilization_seconds", 0
    )


@pytest_asyncio.fixture
async def starting_gate_driver(request, scenario, undamped_settings) -> ScenarioDriver:
    """A fleet that adds a pod and then loses its load while it boots."""
    ready_after = request.param
    driver = scenario(
        pod_capacity=CHANNEL_UNIT_POD_CAPACITY,
        load=[
            LoadPoint(0, STARTING_GATE_QUIET_DEMAND),
            LoadPoint(STARTING_GATE_BURST_AT, STARTING_GATE_BURST_DEMAND),
            LoadPoint(STARTING_GATE_TROUGH_AT, STARTING_GATE_TROUGH_DEMAND),
        ],
        initial_replicas=STARTING_GATE_REPLICAS,
        visible_after=GATED_BOOT_VISIBLE_AFTER,
        ready_after=ready_after or GATED_BOOT_VISIBLE_AFTER,
    )

    await driver.run_until(STARTING_GATE_RUN_SECONDS)
    return driver


@pytest.mark.parametrize(
    "starting_gate_driver, scales_down",
    STARTING_GATE_ARMS,
    ids=STARTING_GATE_ARM_IDS,
    indirect=["starting_gate_driver"],
)
class TestStartingPodsScaleDownGateScenario:
    async def test_the_collapse_only_buys_a_deletion_with_no_pod_starting(
        self, starting_gate_driver, scales_down
    ):
        collapse = events_in(
            starting_gate_driver, STARTING_GATE_TROUGH_AT, STARTING_GATE_WINDOW_END
        )

        assert bool([e for e in collapse if e.direction == "down"]) is scales_down

    async def test_the_deciding_ticks_were_eligible(
        self, starting_gate_driver, scales_down
    ):
        # Non-vacuity for the gated arm and a sanity check for the twin: the
        # collapse really did step availability across the legacy threshold.
        collapse = ticks_in(
            starting_gate_driver, STARTING_GATE_TROUGH_AT, STARTING_GATE_WINDOW_END
        )

        assert collapse and any(
            record.unsmoothed_scale_down_eligible for record in collapse
        )

    async def test_the_window_was_neutralized(self, starting_gate_driver, scales_down):
        # With the trailing window disabled the decision runs on the
        # instantaneous reading, so smoothing cannot be the reason for a
        # refusal. Confirmed from the tick record rather than assumed.
        collapse = ticks_in(
            starting_gate_driver, STARTING_GATE_TROUGH_AT, STARTING_GATE_WINDOW_END
        )

        assert all(
            record.windowed_available == record.total_available for record in collapse
        )

    async def test_the_starting_pod_count_matches_the_arm(
        self, starting_gate_driver, scales_down
    ):
        collapse = ticks_in(
            starting_gate_driver, STARTING_GATE_TROUGH_AT, STARTING_GATE_WINDOW_END
        )
        eligible = [
            record for record in collapse if record.unsmoothed_scale_down_eligible
        ]

        assert all((record.starting_pods == 0) is scales_down for record in eligible)


# ---------------------------------------------------------------------------
# 7. The post-scale-up stabilization window, end to end.
#
# The replay asserts that no scale-down lands inside a stabilization window,
# but on the incident timeline the scale-down cooldown outlives the
# stabilization window every time, so that claim there is a guard rather than
# a discriminator. This scenario is built so the stabilization window is the
# ONLY guard left standing: the cooldown has already elapsed when the fleet
# grows, and the load then stays collapsed long enough for the trailing window
# to fill and start permitting the deletion the window is still refusing.
# ---------------------------------------------------------------------------

STABILIZATION_REPLICAS = 5
STABILIZATION_CAPACITY = STABILIZATION_REPLICAS * CHANNEL_UNIT_POD_CAPACITY

# Quiet demand: below the scale-down deadband so nothing happens while the
# process-start cooldown runs out, and comfortably above the scale-up
# threshold so nothing grows either.
STABILIZATION_QUIET_DEMAND = (
    STABILIZATION_CAPACITY - MIN_CAPACITY - CHANNEL_UNIT_POD_CAPACITY // 2
)

# Then the fleet goes short and adds a pod, the moment the cooldown elapses.
STABILIZATION_BURST_DEMAND = STABILIZATION_CAPACITY - MIN_CAPACITY + 1
STABILIZATION_SCALE_UP_AT = DOWN_COOLDOWN

# ... and the load collapses right after, and stays collapsed. This is the
# case the stabilization window exists for: the pod-step the scale-up just
# added ages into the trailing window and would otherwise reverse the very
# scale-up that produced it, exactly one window later.
STABILIZATION_COLLAPSE_AT = STABILIZATION_SCALE_UP_AT + UP_COOLDOWN
STABILIZATION_WINDOW_SATISFIED_AT = STABILIZATION_COLLAPSE_AT + WINDOW
STABILIZATION_ENDS_AT = STABILIZATION_SCALE_UP_AT + STABILIZATION
STABILIZATION_RUN_SECONDS = STABILIZATION_ENDS_AT + 2 * COLD_POLL


@pytest_asyncio.fixture
async def stabilization_driver(scenario) -> ScenarioDriver:
    """A fleet that grows just as its cooldown expires, then loses its load."""
    driver = scenario(
        pod_capacity=CHANNEL_UNIT_POD_CAPACITY,
        load=[
            LoadPoint(0, STABILIZATION_QUIET_DEMAND),
            LoadPoint(STABILIZATION_SCALE_UP_AT, STABILIZATION_BURST_DEMAND),
            LoadPoint(STABILIZATION_COLLAPSE_AT, TROUGH_STREAMS),
        ],
        initial_replicas=STABILIZATION_REPLICAS,
        # The new pod reports as soon as it is visible, so the starting-pods
        # gate is never what refuses: this scenario is about the window.
        visible_after=GATED_BOOT_VISIBLE_AFTER,
        ready_after=GATED_BOOT_VISIBLE_AFTER,
    )

    await driver.run_until(STABILIZATION_RUN_SECONDS)
    return driver


class TestPostScaleUpStabilizationScenario:
    async def test_the_stabilization_window_outlasts_the_trailing_window(self):
        # The dataset precondition that makes the interval below non-empty.
        assert STABILIZATION_ENDS_AT > STABILIZATION_WINDOW_SATISFIED_AT

    async def test_the_fleet_grew_when_the_load_arrived(self, stabilization_driver):
        assert [event.direction for event in stabilization_driver.scale_events][
            0
        ] == "up"

    async def test_no_scale_down_while_only_stabilization_is_left(
        self, stabilization_driver
    ):
        assert (
            events_in(
                stabilization_driver,
                STABILIZATION_WINDOW_SATISFIED_AT,
                STABILIZATION_ENDS_AT,
            )
            == []
        )

    async def test_the_trailing_window_had_already_stopped_refusing(
        self, stabilization_driver
    ):
        # Non-vacuity: on those ticks the smoothed value itself cleared the
        # deadband, so smoothing was no longer the reason -- nor was the
        # cooldown, which elapsed before the scale-up. Only the stabilization
        # window is left.
        permitted = [
            record
            for record in ticks_in(
                stabilization_driver,
                STABILIZATION_WINDOW_SATISFIED_AT,
                STABILIZATION_ENDS_AT,
            )
            if record.windowed_available is not None
            and record.windowed_available >= MIN_CAPACITY + record.pod_capacity_reported
        ]

        assert permitted

    async def test_the_scale_down_fires_once_the_window_closes(
        self, stabilization_driver
    ):
        # The positive half.
        assert [
            event.direction
            for event in events_in(
                stabilization_driver, STABILIZATION_ENDS_AT, STABILIZATION_RUN_SECONDS
            )
        ] == ["down"]
