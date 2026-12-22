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
    attempt_scale_down,
    capacity_reason,
    expire_cooldowns,
    idle_available,
    starved_available,
)

# A scale-down cooldown short enough to elapse well inside the stabilization
# window, so a test can leave the stabilization window as the only guard still
# holding a freshly constructed instance back.
SHORT_COOLDOWN_SECONDS = 10


async def complete_a_scale_up(autoscaler: Autoscaler, up_time: float) -> None:
    """
    Drive a scale-up that actually executes, at ``up_time``.

    Only a completed scale-up arms the post-scale-up stabilization window, so
    every earlier guard is elapsed first. Callers must have mocked
    ``scale_deployment`` before calling this.

    :param autoscaler: The instance to scale up
    :param up_time: The timestamp of the scale-up
    """
    expire_cooldowns(autoscaler, up_time)
    # noinspection PyProtectedMember
    await autoscaler._try_scale_up(
        up_time,
        current_replicas=FLEET_REPLICAS,
        starting_pods=0,
        reason=capacity_reason(),
    )


class TestCooldownInitialization:
    """
    Pins that the scale-down cooldown is armed from process start.

    A scaler pod that restarts mid-incident has no memory of what the previous
    instance did, so a scale-down cooldown starting at the epoch reads as long
    expired and fires on the very first iteration after the restart. Each test
    builds its Autoscaler inside the test body, after the clock is frozen, and
    derives every timestamp from the frozen clock -- never by reading the
    instance's own ``_last_scale_down_time`` back, which would pass against any
    initial value including 0.
    """

    @pytest.mark.asyncio
    async def test_fresh_instance_does_not_scale_down_before_cooldown(
        self, new_autoscaler, mocker, mock_settings, freezer
    ):
        autoscaler = new_autoscaler()
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        cooldown = scaler_settings.scaler_scale_down_cooldown_seconds

        freezer.tick(datetime.timedelta(seconds=cooldown - 1))
        # The stabilization anchor is armed from process start too, and its
        # window is longer than the cooldown. Back-date it so the cooldown is
        # the only guard this test can be passing on.
        autoscaler._scale_up_stabilization_anchor = (
            time.time() - scaler_settings.scaler_post_scale_up_stabilization_seconds - 1
        )
        await autoscaler._try_scale_down(
            time.time(),
            current_replicas=5,
            windowed_available=200,
            total_available=200,
            pod_capacity=100,
            max_available=80,
            starting_pods=0,
        )

        mock_scale.assert_not_called()

    @pytest.mark.asyncio
    async def test_fresh_instance_scales_down_after_cooldown(
        self, new_autoscaler, mocker, mock_settings, freezer
    ):
        # The half that makes the previous test mean something: it separates a
        # cooldown armed from process start from an unconditional block.
        autoscaler = new_autoscaler()
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        cooldown = scaler_settings.scaler_scale_down_cooldown_seconds

        freezer.tick(datetime.timedelta(seconds=cooldown + 1))
        # Same reason as the previous test: without this the stabilization
        # window, not the cooldown, would decide the outcome.
        autoscaler._scale_up_stabilization_anchor = (
            time.time() - scaler_settings.scaler_post_scale_up_stabilization_seconds - 1
        )
        await autoscaler._try_scale_down(
            time.time(),
            current_replicas=5,
            windowed_available=200,
            total_available=200,
            pod_capacity=100,
            max_available=80,
            starting_pods=0,
        )

        mock_scale.assert_called_once_with(
            namespace="test-namespace",
            deployment_name="test-deployment",
            replicas=4,
        )

    @pytest.mark.asyncio
    async def test_fresh_instance_can_scale_up_immediately(
        self, new_autoscaler, mocker, mock_settings, freezer
    ):
        # Deliberate asymmetry: only the scale-DOWN cooldown is armed from
        # process start. Anchoring the scale-up cooldown too would delay
        # emergency scale-up by a full cooldown after every restart.
        autoscaler = new_autoscaler()
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)

        await autoscaler._try_scale_up(
            time.time(),
            current_replicas=3,
            starting_pods=0,
            reason=capacity_reason(),
        )

        mock_scale.assert_called_once_with(
            namespace="test-namespace",
            deployment_name="test-deployment",
            replicas=4,
        )


@pytest.mark.asyncio
class TestStabilizationWindow:
    """
    Pins the post-scale-up stabilization window.

    Landed as its own state -- ``_scale_up_stabilization_anchor``, initialized
    from ``_process_start_time`` -- and armed inside ``_try_scale_up`` only
    after ``scale_deployment`` has actually executed. It is deliberately NOT
    ``_last_scale_up_time``, which stays 0 so a restarted scaler can still
    scale up immediately and so ``_get_poll_interval`` does not read a fresh
    process as having just scaled. Its length is
    ``scaler_post_scale_up_stabilization_seconds``.
    """

    async def test_a_completed_scale_up_suppresses_a_later_scale_down(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        now = time.time()

        await complete_a_scale_up(autoscaler, now)
        mock_scale.reset_mock()
        await attempt_scale_down(autoscaler, now)

        mock_scale.assert_not_called()

    @pytest.mark.parametrize(
        "offset,expected_scaled",
        [(-1, False), (0, True), (1, True)],
    )
    async def test_suppression_lifts_when_the_window_has_elapsed(
        self,
        autoscaler,
        mocker,
        mock_settings,
        cleanup_autoscaler,
        offset,
        expected_scaled,
    ):
        # The boundary pair, offsets derived from the patched setting. The
        # comparison is "time since the scale-up < the window", so a scale-down
        # exactly one window later is already allowed.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        up_time = time.time()
        stabilization = scaler_settings.scaler_post_scale_up_stabilization_seconds

        await complete_a_scale_up(autoscaler, up_time)
        mock_scale.reset_mock()
        await attempt_scale_down(autoscaler, up_time + stabilization + offset)

        assert mock_scale.called is expected_scaled

    @pytest.mark.parametrize(
        "refusal,starting_pods,at_max_replicas,in_scale_up_cooldown",
        [
            ("pods are still starting", 1, False, False),
            ("already at max replicas", 0, True, False),
            ("inside the scale-up cooldown", 0, False, True),
        ],
    )
    async def test_a_refused_scale_up_does_not_arm_the_window(
        self,
        autoscaler,
        mocker,
        mock_settings,
        cleanup_autoscaler,
        refusal,
        starting_pods,
        at_max_replicas,
        in_scale_up_cooldown,
    ):
        # Only a scale-up that actually added capacity may hold scale-down off.
        # Stamping the anchor before _try_scale_up's early returns is an easy
        # slip and is otherwise invisible. The mock is deliberately not reset:
        # a scale-up that wrongly executed would both arm the window and show
        # up as a second call, so either failure mode breaks this assertion.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        now = time.time()
        expire_cooldowns(autoscaler, now)
        if in_scale_up_cooldown:
            autoscaler._last_scale_up_time = now
        current_replicas = (
            scaler_settings.scaler_max_replicas if at_max_replicas else FLEET_REPLICAS
        )

        await autoscaler._try_scale_up(
            now,
            current_replicas=current_replicas,
            starting_pods=starting_pods,
            reason=capacity_reason(),
        )
        await attempt_scale_down(autoscaler, now)

        mock_scale.assert_called_once_with(
            namespace="test-namespace",
            deployment_name="test-deployment",
            replicas=FLEET_REPLICAS - 1,
        )

    async def test_a_second_scale_up_is_allowed_while_scale_down_is_suppressed(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # The window is state of its own with a duration of its own, pinned
        # without reading a private field: one scale-up cooldown after a
        # scale-up (10s as mock_settings patches it) the fleet may grow again,
        # while the much longer stabilization window (600s) still refuses to
        # let it shrink. Reusing _last_scale_up_time for both would make the
        # two decisions agree.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        up_time = time.time()
        await complete_a_scale_up(autoscaler, up_time)
        mock_scale.reset_mock()
        later = up_time + scaler_settings.scaler_scale_up_cooldown_seconds + 1

        await autoscaler._try_scale_up(
            later,
            current_replicas=FLEET_REPLICAS,
            starting_pods=0,
            reason=capacity_reason(),
        )
        await attempt_scale_down(autoscaler, later)

        # The single call is the scale-UP: the scale-down attempt at the same
        # instant added nothing.
        mock_scale.assert_called_once_with(
            namespace="test-namespace",
            deployment_name="test-deployment",
            replicas=FLEET_REPLICAS + 1,
        )

    async def test_a_scale_down_does_not_arm_the_window(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # After a scale-down the next one is governed by the scale-down
        # cooldown alone. The assertion is unambiguous about which guard is
        # doing the work because mock_settings patches the stabilization window
        # (600s) longer than the cooldown (300s): had the scale-down armed the
        # window, the second attempt one cooldown later would still be inside
        # it and refused.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        first = time.time()
        expire_cooldowns(autoscaler, first)
        second = first + scaler_settings.scaler_scale_down_cooldown_seconds + 1

        await attempt_scale_down(autoscaler, first)
        await attempt_scale_down(autoscaler, second)

        assert mock_scale.call_count == 2

    @pytest.mark.parametrize(
        "offset,expected_scaled",
        [(-1, False), (0, True)],
    )
    async def test_a_fresh_instance_is_held_by_the_window_from_process_start(
        self,
        new_autoscaler,
        mocker,
        mock_settings,
        freezer,
        offset,
        expected_scaled,
    ):
        # The anchor's process-start initialization, made observable. At the
        # default sizing the process-start-armed scale-down cooldown dominates
        # and hides it, so the cooldown is patched short and the stabilization
        # window left long: past the cooldown but inside the window, the window
        # is the only guard that can still refuse. Had the anchor been left at
        # 0 -- amnesia across a restart -- the first case would scale down.
        mocker.patch.object(
            scaler_settings,
            "scaler_scale_down_cooldown_seconds",
            SHORT_COOLDOWN_SECONDS,
        )
        autoscaler = new_autoscaler()
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        stabilization = scaler_settings.scaler_post_scale_up_stabilization_seconds

        freezer.tick(datetime.timedelta(seconds=stabilization + offset))
        await attempt_scale_down(autoscaler, time.time())

        assert mock_scale.called is expected_scaled


@pytest.mark.asyncio
class TestScaleUpIsNotSmoothed:
    """
    Pins the asymmetry: only the scale-DOWN input is smoothed.

    Running out of capacity is an emergency, so the scale-up branch compares
    the instantaneous reading and nothing else -- no warm-up, no window delay.
    ``TestTryScaleUp`` and ``TestCooldownInitialization`` cover the up path's
    own guards; the subject here is that the window does not reach it.
    """

    async def test_a_stale_high_window_does_not_delay_scale_up(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # The single most important assertion in the smoothing work: the fleet
        # has just fallen below the minimum while the trailing minimum is still
        # reporting the pre-incident glut, and the scale-up happens on that
        # very read.
        mock_scale_up = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_up", mock_scale_up)

        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=starved_available(),
            windowed_available=idle_available(),
            pod_capacity=DEFAULT_POD_CAPACITY,
            max_available=MAX_AVAILABLE_PER_POD,
            current_replicas=FLEET_REPLICAS,
            starting_pods=0,
        )

        mock_scale_up.assert_called_once()

    async def test_a_stale_low_window_does_not_provoke_scale_up(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # The converse: the smoothed value must not leak into the up
        # comparison. Recovered capacity means no scale-up, whatever the
        # trailing minimum still remembers.
        mock_scale_up = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_up", mock_scale_up)

        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=idle_available(),
            windowed_available=starved_available(),
            pod_capacity=DEFAULT_POD_CAPACITY,
            max_available=MAX_AVAILABLE_PER_POD,
            current_replicas=FLEET_REPLICAS,
            starting_pods=0,
        )

        mock_scale_up.assert_not_called()

    async def test_a_fresh_instance_scales_up_on_its_very_first_poll(
        self, new_autoscaler, mock_settings, freezer, poll_driver
    ):
        # End to end, through the real recording seam: on the first poll the
        # window has no minimum to give (it reports None until the process has
        # been up a full window), and the scale-up still fires immediately.
        autoscaler = new_autoscaler()
        driver = poll_driver(autoscaler, freezer)

        await driver.poll(starved_available())

        driver.scale_deployment.assert_called_once_with(
            namespace="test-namespace",
            deployment_name="test-deployment",
            replicas=FLEET_REPLICAS + 1,
        )


@pytest.mark.asyncio
class TestScaleDownGateObservability:
    """
    The two observable consequences of the scale-down guard ORDER.

    The guards are side-effect-free early returns, so their order has no
    observable consequence beyond (i) whether a refused decision consumed the
    cooldown and (ii) which reason is logged. Nothing here asserts branch order
    through patched private methods, which would only restate the source.
    """

    async def test_a_refusal_by_the_stabilization_window_does_not_consume_the_cooldown(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # The stabilization guard sits ahead of the cooldown so the cooldown is
        # never consulted or stamped for a decision that was going to be
        # refused anyway. If the refused attempt had stamped
        # _last_scale_down_time, the second attempt -- at the same instant,
        # with only the stabilization window lifted -- would land inside a
        # fresh cooldown and be refused too.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        now = time.time()
        await complete_a_scale_up(autoscaler, now)
        mock_scale.reset_mock()

        await attempt_scale_down(autoscaler, now)
        autoscaler._scale_up_stabilization_anchor = (
            now - scaler_settings.scaler_post_scale_up_stabilization_seconds - 1
        )
        await attempt_scale_down(autoscaler, now)

        mock_scale.assert_called_once_with(
            namespace="test-namespace",
            deployment_name="test-deployment",
            replicas=FLEET_REPLICAS - 1,
        )

    async def test_the_reported_reason_when_two_guards_refuse_at_once(
        self,
        autoscaler,
        mocker,
        mock_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        # The one logging assertion this file spends, and the only way the
        # relative order of two side-effect-free guards is observable at all.
        # The instance is simultaneously inside the stabilization window and
        # inside the scale-down cooldown; the stabilization guard is checked
        # first, so it is the reason the operator gets. The LEVEL is as much
        # the contract as the text: "why did it not scale down" is answerable
        # from Loki only above DEBUG, which is what production runs at. The
        # surrounding refusals are INFO too, so the cooldown would also log if
        # it were reached; an INFO-level capture of the whole attempt that
        # contains exactly this line pins that the stabilization guard wins.
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        now = time.time()
        stabilization = scaler_settings.scaler_post_scale_up_stabilization_seconds
        await complete_a_scale_up(autoscaler, now)
        autoscaler._last_scale_down_time = now
        autoscaler_info_logs.clear()

        await attempt_scale_down(autoscaler, now)

        assert [
            f"{record.levelname} {record.message}"
            for record in autoscaler_info_logs.records
        ] == [f"INFO In post-scale-up stabilization window (0s/{stabilization}s)"]
