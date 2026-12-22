# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import time
from unittest.mock import AsyncMock

import pytest

from notification_common.scaler.autoscaler import Autoscaler
from notification_common.scaler.scaler_settings import scaler_settings
from tests.scaler.autoscaler.conftest import (
    DEFAULT_POD_CAPACITY,
    FLEET_REPLICAS,
    MAX_AVAILABLE_PER_POD,
    POLL_STEP_SECONDS,
    busy_available,
    expire_cooldowns,
    idle_available,
    starved_available,
)


def feed_window(
    autoscaler: Autoscaler, samples: list[tuple[int, int]], now: float
) -> int | None:
    """
    Record samples through the real recording seam and return the window
    minimum reported for the last of them.

    ``_record_available_capacity`` takes the observation timestamp as an
    argument, so handing it historical timestamps drives the real pruning
    logic. The deque behind it is never touched directly, which is what keeps
    these tests off the implementation's internals.

    :param autoscaler: The instance whose window should be fed
    :param samples: ``(age_in_seconds, total_available)`` pairs, oldest first
    :param now: The timestamp the ages are measured back from
    :return: The trailing window minimum after the last sample, or None when
        the window is not yet backed by observation
    """
    windowed = None
    for age, total_available in samples:
        # noinspection PyProtectedMember
        windowed = autoscaler._record_available_capacity(now - age, total_available)
    return windowed


@pytest.mark.asyncio
class TestScaleDownWindow:
    """
    Pins the landed smoothing of the scale-down input.

    It is a trailing MINIMUM over timestamped ``(now, total_available)``
    samples, pruned by AGE in seconds (``scaler_scale_down_window_seconds``)
    and never by sample count -- so the effective window does not change when
    adaptive polling switches between the hot and cold intervals. The sample is
    recorded in ``_scaling_iteration``, once per iteration that produced
    metrics, and the minimum that recording returns is handed to the decision
    as an argument. These tests therefore drive whole polls, or the recording
    seam itself, rather than calling the decision with a value of their own.

    The arithmetic every test below leans on: ``mock_settings`` patches
    ``scaler_min_available_capacity`` to 30, and a uniform pod capacity of 100
    puts the scale-down deadband at 130.
    """

    async def test_a_load_trough_shorter_than_the_window_does_not_scale_down(
        self,
        new_autoscaler,
        mock_settings,
        short_scale_down_window,
        freezer,
        poll_driver,
    ):
        # "Trough" is a trough in LOAD, which is a SPIKE in available capacity:
        # the incident's collapse from 140 streams to 10 sends total_available
        # up, not down. The window's job is to keep the busy reading in play
        # long enough that a spike shorter than the window cannot buy a pod
        # deletion, even with every other guard already elapsed.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer)
        window = short_scale_down_window

        await driver.poll_for(busy_available(), duration=window + POLL_STEP_SECONDS)
        await driver.poll_for(
            idle_available(), duration=window - POLL_STEP_SECONDS, clear_gates=True
        )

        driver.scale_deployment.assert_not_called()

    async def test_a_load_trough_longer_than_the_window_does_scale_down(
        self,
        new_autoscaler,
        mock_settings,
        short_scale_down_window,
        freezer,
        poll_driver,
    ):
        # The half that makes the previous test mean something: sustained
        # excess capacity is still allowed to give a pod back, so the test
        # above is not passing against an unconditional block.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer)
        window = short_scale_down_window

        await driver.poll_for(busy_available(), duration=window + POLL_STEP_SECONDS)
        await driver.poll_for(
            idle_available(), duration=window + 2 * POLL_STEP_SECONDS, clear_gates=True
        )

        assert (
            driver.scale_deployment.call_args.kwargs["replicas"] == FLEET_REPLICAS - 1
        )

    async def test_decision_uses_the_window_minimum_not_the_latest_or_the_mean(
        self, new_autoscaler, mocker, mock_settings, short_scale_down_window, freezer
    ):
        # The reduction discriminator. Against a deadband of 130 the retained
        # samples are 230, 31, 230: the latest (230) clears it and so does the
        # arithmetic mean (163), so a last-value-wins or EWMA implementation
        # would scale down here. Only the minimum (31) refuses.
        autoscaler = new_autoscaler()
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        window = short_scale_down_window
        freezer.tick(datetime.timedelta(seconds=window + 1))
        now = time.time()

        windowed = feed_window(
            autoscaler,
            [
                (window, idle_available()),
                (window // 2, busy_available()),
                (0, idle_available()),
            ],
            now,
        )
        expire_cooldowns(autoscaler, now)
        await autoscaler._make_scaling_decision(
            now=now,
            total_available=idle_available(),
            windowed_available=windowed,
            pod_capacity=DEFAULT_POD_CAPACITY,
            max_available=MAX_AVAILABLE_PER_POD,
            current_replicas=FLEET_REPLICAS,
            starting_pods=0,
        )

        mock_scale.assert_not_called()

    @pytest.mark.parametrize(
        "position,extra_age,expected_scaled",
        [
            ("at the cutoff", 0, False),
            ("one second past the cutoff", 1, True),
        ],
    )
    async def test_window_edge_retains_the_sample_covering_the_cutoff(
        self,
        new_autoscaler,
        mocker,
        mock_settings,
        short_scale_down_window,
        freezer,
        position,
        extra_age,
        expected_scaled,
    ):
        # The landed prune drops a sample only once the sample behind it has
        # itself aged to or past the cutoff, which keeps the newest reading at
        # or before the cutoff and so covers the window edge to edge. A busy
        # reading sitting exactly ``window`` seconds back therefore still holds
        # the minimum down; one second later, with a newer reading now covering
        # the cutoff, it is dropped.
        autoscaler = new_autoscaler()
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        window = short_scale_down_window
        freezer.tick(datetime.timedelta(seconds=window + extra_age + 1))
        now = time.time()

        windowed = feed_window(
            autoscaler,
            [(window + extra_age, busy_available())]
            + [
                (age, idle_available()) for age in range(window - 1 + extra_age, -1, -1)
            ],
            now,
        )
        expire_cooldowns(autoscaler, now)
        await autoscaler._make_scaling_decision(
            now=now,
            total_available=idle_available(),
            windowed_available=windowed,
            pod_capacity=DEFAULT_POD_CAPACITY,
            max_available=MAX_AVAILABLE_PER_POD,
            current_replicas=FLEET_REPLICAS,
            starting_pods=0,
        )

        assert mock_scale.called is expected_scaled

    async def test_readings_taken_on_the_scale_up_branch_still_hold_the_window_down(
        self,
        new_autoscaler,
        mock_settings,
        short_scale_down_window,
        freezer,
        poll_driver,
    ):
        # Every iteration that produced metrics records a sample, whichever
        # branch the decision then takes. Recording only on the scale-down
        # branch would leave a hole exactly where it hurts: the readings taken
        # while the fleet was starved would be missing, the window would still
        # hold the pre-burst high readings, and the first eligible read after
        # the burst would hand a pod straight back -- the whipsaw the window
        # exists to damp.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer)
        window = short_scale_down_window

        await driver.poll_for(idle_available(), duration=window + POLL_STEP_SECONDS)
        await driver.poll_for(starved_available(), duration=2 * POLL_STEP_SECONDS)
        driver.scale_deployment.reset_mock()
        driver.advance(POLL_STEP_SECONDS)
        expire_cooldowns(autoscaler)
        await driver.poll(idle_available())

        driver.scale_deployment.assert_not_called()

    async def test_a_zero_length_window_falls_back_to_the_instantaneous_reading(
        self, new_autoscaler, mocker, mock_settings, freezer, poll_driver
    ):
        # The operator escape hatch, and the one setting that could empty the
        # container the minimum is taken over: min() of an empty sequence
        # raises ValueError, which _main_loop's broad except would swallow into
        # a scaler that logs and never scales again. The prune keeps the newest
        # sample unconditionally and the elapsed-time guard cannot bite at zero,
        # so a zero-length window degenerates to the instantaneous reading with
        # no warm-up rather than raising.
        mocker.patch.object(scaler_settings, "scaler_scale_down_window_seconds", 0)
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer)
        expire_cooldowns(autoscaler)

        await driver.poll(idle_available())

        assert (
            driver.scale_deployment.call_args.kwargs["replicas"] == FLEET_REPLICAS - 1
        )


@pytest.mark.asyncio
class TestScaleDownWindowInitialization:
    """
    Pins the window's no-amnesia initialization.

    The landed mechanism is an elapsed-time guard, not a synthetic seed sample
    and not a separate anchor field: ``_record_available_capacity`` returns
    None -- which forbids scale-down -- until ``now - _process_start_time``
    reaches the window length. A scaler that restarts mid-incident therefore
    has to watch a full window itself before it may hand any capacity back.

    A second None guard backs it up for the startup-blackout case, where the
    process is old enough but metrics only began arriving recently so no
    retained sample reaches back to the cutoff. The two overlap for an instance
    whose samples all postdate its own start, which is why the last test here
    -- feeding both instances a sample history that predates the younger one's
    construction -- is the one that isolates the elapsed-time guard.
    """

    async def test_a_fresh_instance_does_not_scale_down_before_the_window_elapses(
        self,
        new_autoscaler,
        mock_settings,
        short_scale_down_window,
        freezer,
        poll_driver,
    ):
        # Sustained, comfortably eligible readings from the first poll on, with
        # the cooldown and stabilization guards explicitly elapsed before every
        # poll, so the only thing left to refuse is the unwarmed window.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer)

        await driver.poll_for(
            idle_available(),
            duration=short_scale_down_window - POLL_STEP_SECONDS,
            clear_gates=True,
        )

        driver.scale_deployment.assert_not_called()

    async def test_a_fresh_instance_scales_down_once_the_window_elapses(
        self,
        new_autoscaler,
        mock_settings,
        short_scale_down_window,
        freezer,
        poll_driver,
    ):
        # The other half: the warm-up expires rather than blocking forever.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer)

        await driver.poll_for(
            idle_available(),
            duration=short_scale_down_window + 2 * POLL_STEP_SECONDS,
            clear_gates=True,
        )

        assert (
            driver.scale_deployment.call_args.kwargs["replicas"] == FLEET_REPLICAS - 1
        )

    @pytest.mark.parametrize(
        "process_age,expected_scaled",
        [("older than the window", True), ("just restarted", False)],
    )
    async def test_identical_samples_act_only_for_a_process_older_than_the_window(
        self,
        new_autoscaler,
        mocker,
        mock_settings,
        short_scale_down_window,
        freezer,
        process_age,
        expected_scaled,
    ):
        # The discriminator against a plain minimum over the retained samples.
        # Both instances are given the same readings at the same timestamps and
        # asked at the same "now"; the only difference is when the process
        # itself started, and a sample-only implementation would answer
        # identically for both.
        window = short_scale_down_window
        if process_age == "older than the window":
            autoscaler = new_autoscaler()
            freezer.tick(datetime.timedelta(seconds=window + 1))
        else:
            freezer.tick(datetime.timedelta(seconds=window + 1))
            autoscaler = new_autoscaler()
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        now = time.time()

        windowed = feed_window(
            autoscaler,
            [(age, idle_available()) for age in range(window, -1, -POLL_STEP_SECONDS)],
            now,
        )
        expire_cooldowns(autoscaler, now)
        await autoscaler._make_scaling_decision(
            now=now,
            total_available=idle_available(),
            windowed_available=windowed,
            pod_capacity=DEFAULT_POD_CAPACITY,
            max_available=MAX_AVAILABLE_PER_POD,
            current_replicas=FLEET_REPLICAS,
            starting_pods=0,
        )

        assert mock_scale.called is expected_scaled
