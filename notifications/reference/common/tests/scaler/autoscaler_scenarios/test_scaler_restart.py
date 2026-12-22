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
    MIN_REPLICAS,
    scale_downs,
)

# Every test here drives the async iteration seam.
pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# 5. The process-start cooldown end to end: a scaler that restarts mid-load
#    cannot bypass the guards by having forgotten them.
# ---------------------------------------------------------------------------

RESTART_REPLICAS = 5

# Load low enough that the fleet is scale-down eligible on the very first
# iteration and stays that way: this scenario is only interesting while the
# instantaneous reading is continuously begging for a deletion.
RESTART_DEMAND = 40

RESTART_TAIL_SECONDS = 2 * COLD_POLL

# The three guards a restart must not be able to bypass, all of them anchored
# at _process_start_time.
RESTART_GUARD_FIELDS = (
    "scaler_scale_down_cooldown_seconds",
    "scaler_post_scale_up_stabilization_seconds",
    "scaler_scale_down_window_seconds",
)

# One arm per guard. At the shipped defaults the cooldown dominates the other
# two outright (1800 > 600 > 300), so a single arm would only ever prove the
# cooldown and the tests would pass against a build whose other two anchors
# had been reset to the epoch. Each arm therefore switches off the guards
# above it at their documented disabling value, leaving the next one down as
# the only thing between a freshly restarted scaler and a deletion. The
# arms are named for the guard each one leaves standing.
#
# Caveat on the last arm's name. Through this seam the pods report from t0, so
# the trailing window fills from t0 too: its elapsed-time guard and the
# startup-blackout guard become indistinguishable here -- either one alone
# produces the same refusal, and "window-no-amnesia" therefore does NOT
# discriminate between them. It is a real end-to-end check that SOMETHING
# window-side survives a restart, not evidence about which. The discriminating
# coverage is unit-level, in tests/scaler/autoscaler/test_scale_down_window.py.
RESTART_ARMS = [
    (),
    ("scaler_scale_down_cooldown_seconds",),
    (
        "scaler_scale_down_cooldown_seconds",
        "scaler_post_scale_up_stabilization_seconds",
    ),
]
RESTART_ARM_IDS = ["scale-down-cooldown", "stabilization-anchor", "window-no-amnesia"]


def live_guard_horizon() -> float:
    """
    How long a fresh process must run before any guard can permit a deletion.

    Read off the live settings rather than the declared defaults, because the
    restart arms disable guards one at a time.

    :return: The longest process-start-anchored guard currently configured
    """
    return max(getattr(scaler_settings, field) for field in RESTART_GUARD_FIELDS)


@pytest_asyncio.fixture
async def restart_driver(
    request, mocker, scenario, scenario_settings
) -> ScenarioDriver:
    """
    A fresh Autoscaler under the harness clock, on immediately eligible load.

    The scenario factory constructs the instance itself, after the fake clock
    is installed, so ``_process_start_time`` is the scenario's t0 -- which is
    what makes "the scaler just restarted" the state under test. It is never
    the ``autoscaler`` fixture from ``tests/scaler/autoscaler/conftest.py``,
    whose construction order relative to time control is not guaranteed.
    Nothing here reads a private timestamp back off the instance; every offset
    comes from the patched settings and t0.
    """
    for field in request.param:
        mocker.patch.object(scaler_settings, field, 0)

    driver = scenario(
        pod_capacity=CHANNEL_UNIT_POD_CAPACITY,
        load=[LoadPoint(0, RESTART_DEMAND)],
        initial_replicas=RESTART_REPLICAS,
    )

    await driver.run_until(live_guard_horizon())
    return driver


@pytest.mark.parametrize(
    "restart_driver", RESTART_ARMS, ids=RESTART_ARM_IDS, indirect=True
)
class TestScalerRestartMidLoad:
    async def test_no_scale_down_before_the_guard_horizon(self, restart_driver):
        assert restart_driver.scale_events == ()

    async def test_the_fleet_was_eligible_the_whole_time(self, restart_driver):
        # Non-vacuity: the legacy rule would have deleted a pod on the
        # first iteration after the restart, and on every one after it.
        assert all(
            record.unsmoothed_scale_down_eligible for record in restart_driver.ticks
        )

    async def test_the_fleet_stayed_above_the_floor_the_whole_time(
        self, restart_driver
    ):
        # ... and the replica floor was never the reason, either.
        assert all(record.replicas > MIN_REPLICAS for record in restart_driver.ticks)

    async def test_the_scale_down_fires_once_the_horizon_passes(self, restart_driver):
        # The positive half. Without it this whole class passes against a
        # scaler that never scales down at all. Only the FIRST event is
        # pinned: the arms that disable the cooldown legitimately keep
        # deleting on subsequent ticks until the fleet reaches the floor.
        await restart_driver.run_until(live_guard_horizon() + RESTART_TAIL_SECONDS)
        directions = [event.direction for event in restart_driver.scale_events]

        assert directions[:1] == ["down"]

    async def test_the_scale_down_waits_for_the_whole_horizon(self, restart_driver):
        horizon = live_guard_horizon()

        await restart_driver.run_until(horizon + RESTART_TAIL_SECONDS)

        assert scale_downs(restart_driver)[0].t >= horizon
