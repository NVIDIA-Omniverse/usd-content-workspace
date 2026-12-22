# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time
from unittest.mock import AsyncMock

import pytest

from notification_common.scaler.autoscaler import Autoscaler
from notification_common.scaler.scaler_settings import scaler_settings
from tests.scaler.autoscaler.conftest import (
    capacity_reason,
    expire_cooldowns,
    logged_lines,
    make_metrics,
)


@pytest.mark.asyncio
class TestTryScaleUp:
    async def test_scales_up_when_below_min_capacity(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)

        # The caller reached _try_scale_up, so the branch above it already
        # judged the capacity too low; nothing here re-checks it -- not even
        # the reason, which is rendered verbatim.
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

    async def test_does_not_scale_during_cooldown(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)

        autoscaler._last_scale_up_time = time.time()

        await autoscaler._try_scale_up(
            time.time(),
            current_replicas=3,
            starting_pods=0,
            reason=capacity_reason(),
        )

        mock_scale.assert_not_called()

    async def test_does_not_scale_above_max_replicas(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)

        await autoscaler._try_scale_up(
            time.time(),
            current_replicas=10,
            starting_pods=0,
            reason=capacity_reason(),
        )

        mock_scale.assert_not_called()

    async def test_does_not_scale_when_pods_starting(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale = AsyncMock()
        mocker.patch.object(
            autoscaler._k8s_client,
            "scale_deployment",
            mock_scale,
        )

        await autoscaler._try_scale_up(
            time.time(),
            current_replicas=3,
            starting_pods=1,
            reason=capacity_reason(),
        )

        mock_scale.assert_not_called()


@pytest.mark.asyncio
class TestTryScaleUpSuppressionLogLevels:
    """
    The scale-up suppression lines are INFO, not DEBUG.

    Both "why did it not scale up" answers -- pods still starting, and the
    scale-up cooldown -- have to survive production log levels for an incident
    timeline to reconstruct the refusal, so each is re-leveled to INFO. The
    ``autoscaler_info_logs`` fixture caps the module logger at INFO, so a line
    still emitted at DEBUG would be filtered out and never captured: seeing the
    message at INFO here is exactly the proof it is no longer DEBUG.
    """

    async def test_skip_starting_line_is_info(
        self,
        autoscaler,
        mocker,
        mock_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        autoscaler_info_logs.clear()

        await autoscaler._try_scale_up(
            time.time(),
            current_replicas=3,
            starting_pods=2,
            reason=capacity_reason(),
        )

        assert logged_lines(autoscaler_info_logs) == [
            ("INFO", "Skipping scale-up: 2 pod(s) still starting")
        ]

    async def test_cooldown_line_is_info(
        self,
        autoscaler,
        mocker,
        mock_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        now = time.time()
        autoscaler._last_scale_up_time = now
        cooldown = scaler_settings.scaler_scale_up_cooldown_seconds
        autoscaler_info_logs.clear()

        await autoscaler._try_scale_up(
            now,
            current_replicas=3,
            starting_pods=0,
            reason=capacity_reason(),
        )

        assert logged_lines(autoscaler_info_logs) == [
            ("INFO", f"In scale-up cooldown (0s/{cooldown}s)")
        ]


@pytest.mark.asyncio
class TestTryScaleDown:
    async def test_scales_down_when_excess_capacity(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        expire_cooldowns(autoscaler)

        # min_available=30, pod_capacity=100
        # Scale down when: total_available >= 30 + 100 = 130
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

    async def test_does_not_scale_during_cooldown(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)

        # Elapse the earlier guards, then re-arm only the cooldown, so this
        # pins the cooldown rather than the stabilization window a freshly
        # constructed instance also starts inside.
        expire_cooldowns(autoscaler)
        autoscaler._last_scale_down_time = time.time()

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

    async def test_does_not_scale_below_min_replicas(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        # Elapse the cooldown so this pins the min-replicas guard, not the
        # cooldown.
        expire_cooldowns(autoscaler)

        await autoscaler._try_scale_down(
            time.time(),
            current_replicas=1,
            windowed_available=200,
            total_available=200,
            pod_capacity=100,
            max_available=80,
            starting_pods=0,
        )

        mock_scale.assert_not_called()

    @pytest.mark.parametrize(
        "starting_pods,expected_scaled",
        [(0, True), (1, False), (3, False)],
    )
    async def test_starting_pods_block_scale_down(
        self,
        autoscaler,
        mocker,
        mock_settings,
        cleanup_autoscaler,
        starting_pods,
        expected_scaled,
    ):
        # No scale-down while any pod is still starting. Every argument other
        # than starting_pods is byte-identical across the cases, and the
        # cooldowns are explicitly elapsed, so the starting-pods gate is the
        # only thing that can differ.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        expire_cooldowns(autoscaler)

        await autoscaler._try_scale_down(
            time.time(),
            current_replicas=5,
            windowed_available=200,
            total_available=200,
            pod_capacity=100,
            max_available=80,
            starting_pods=starting_pods,
        )

        assert mock_scale.called is expected_scaled

    async def test_gated_call_does_not_consume_the_scale_down_cooldown(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # The gate is checked before the cooldown, so a refused call must not
        # stamp _last_scale_down_time. Asserted through the mock rather than by
        # reading the timestamp back, so an implementation that stamps and
        # then returns is caught.
        mock_scale = AsyncMock()
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", mock_scale)
        now = time.time()
        expire_cooldowns(autoscaler, now)

        await autoscaler._try_scale_down(
            now,
            current_replicas=5,
            windowed_available=200,
            total_available=200,
            pod_capacity=100,
            max_available=80,
            starting_pods=1,
        )
        await autoscaler._try_scale_down(
            now,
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
class TestTryScaleDownSuppressionLogLevels:
    """
    The scale-down suppression lines are INFO, not DEBUG.

    The three gates re-leveled here -- pods still starting, the scale-down
    cooldown, and already-at-min-replicas -- join the stabilization line
    (already INFO) so the refusal reason is reconstructable from production logs
    whichever gate wins. Each test isolates one gate by clearing the gates ahead
    of it, and the ``autoscaler_info_logs`` fixture caps the module logger at
    INFO, so a line still at DEBUG would be filtered out rather than captured.
    """

    async def test_skip_starting_line_is_info(
        self,
        autoscaler,
        mocker,
        mock_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        # The starting-pods gate is checked first, so no other gate has to be
        # elapsed for it to be the reason.
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        autoscaler_info_logs.clear()

        await autoscaler._try_scale_down(
            time.time(),
            current_replicas=5,
            windowed_available=200,
            total_available=200,
            pod_capacity=100,
            max_available=80,
            starting_pods=3,
        )

        assert logged_lines(autoscaler_info_logs) == [
            ("INFO", "Skipping scale-down: 3 pod(s) still starting")
        ]

    async def test_cooldown_line_is_info(
        self,
        autoscaler,
        mocker,
        mock_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        # Elapse the earlier guards, then re-arm only the cooldown so it is the
        # gate that fires (mirrors test_does_not_scale_during_cooldown).
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        now = time.time()
        expire_cooldowns(autoscaler, now)
        autoscaler._last_scale_down_time = now
        cooldown = scaler_settings.scaler_scale_down_cooldown_seconds
        autoscaler_info_logs.clear()

        await autoscaler._try_scale_down(
            now,
            current_replicas=5,
            windowed_available=200,
            total_available=200,
            pod_capacity=100,
            max_available=80,
            starting_pods=0,
        )

        assert logged_lines(autoscaler_info_logs) == [
            ("INFO", f"In scale-down cooldown (0s/{cooldown}s)")
        ]

    async def test_already_at_min_line_is_info(
        self,
        autoscaler,
        mocker,
        mock_settings,
        cleanup_autoscaler,
        autoscaler_info_logs,
    ):
        # Elapse the cooldown and stabilization so the min-replicas gate is the
        # one that fires.
        mocker.patch.object(autoscaler._k8s_client, "scale_deployment", AsyncMock())
        expire_cooldowns(autoscaler)
        min_replicas = scaler_settings.scaler_min_replicas
        autoscaler_info_logs.clear()

        await autoscaler._try_scale_down(
            time.time(),
            current_replicas=min_replicas,
            windowed_available=200,
            total_available=200,
            pod_capacity=100,
            max_available=80,
            starting_pods=0,
        )

        assert logged_lines(autoscaler_info_logs) == [
            ("INFO", f"Already at min replicas ({min_replicas})")
        ]


@pytest.mark.asyncio
class TestMakeScalingDecision:
    async def test_scales_up_when_available_below_minimum(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale_up = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_up", mock_scale_up)

        # total_available=29 < min_available_capacity=30
        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=29,
            windowed_available=29,
            pod_capacity=100,
            max_available=29,
            current_replicas=3,
            starting_pods=0,
        )

        mock_scale_up.assert_called_once()

    async def test_does_not_scale_up_when_above_minimum(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale_up = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_up", mock_scale_up)

        # total_available=60 >= min_available_capacity=30
        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=60,
            windowed_available=60,
            pod_capacity=100,
            max_available=30,
            current_replicas=3,
            starting_pods=0,
        )

        mock_scale_up.assert_not_called()

    async def test_scales_down_when_excess_capacity(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale_down = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_down", mock_scale_down)

        # total_available=200 >= min(30) + pod_capacity(100) = 130
        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=200,
            windowed_available=200,
            pod_capacity=100,
            max_available=80,
            current_replicas=5,
            starting_pods=0,
        )

        mock_scale_down.assert_called_once()

    async def test_does_not_scale_down_when_would_go_below_minimum(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale_down = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_down", mock_scale_down)

        # total_available=100 < min(30) + pod_capacity(100) = 130
        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=100,
            windowed_available=100,
            pod_capacity=100,
            max_available=50,
            current_replicas=3,
            starting_pods=0,
        )

        mock_scale_down.assert_not_called()

    async def test_no_action_in_safe_zone(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        mock_scale_up = AsyncMock()
        mock_scale_down = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_up", mock_scale_up)
        mocker.patch.object(autoscaler, "_try_scale_down", mock_scale_down)

        # total_available=80, min=30, min+pod_capacity=130
        # 80 >= 30 (no scale up) but 80 < 130 (no scale down)
        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=80,
            windowed_available=80,
            pod_capacity=100,
            max_available=40,
            current_replicas=3,
            starting_pods=0,
        )

        mock_scale_up.assert_not_called()
        mock_scale_down.assert_not_called()

    async def test_forwards_starting_pods_to_try_scale_down(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # The starting-pods gate lives inside _try_scale_down, so a decision
        # path that drops the argument disables the gate silently.
        mock_scale_down = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_down", mock_scale_down)

        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=200,
            windowed_available=200,
            pod_capacity=100,
            max_available=80,
            current_replicas=5,
            starting_pods=2,
        )

        # The landed call forwards positionally:
        # (now, current_replicas, windowed_available, total_available,
        #  pod_capacity, max_available, starting_pods)
        assert mock_scale_down.call_args.args[6] == 2

    async def test_zero_capacity_at_index_zero_no_longer_reaches_scale_down(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # Task success criterion 1, in direct-argument form. A terminating pod
        # sorts first and reports channels_total=0. Under the old metrics[0]
        # rule pod_capacity would be 0, the deadband would collapse to
        # "total_available >= 30", and this fleet (100 available) would have
        # scaled down. The max rule keeps pod_capacity at 100, so the deadband
        # is 130 and the fleet is left alone.
        mock_scale_down = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_down", mock_scale_down)
        metrics = [make_metrics(1, 0, 0), make_metrics(2, 50), make_metrics(3, 50)]
        total_available, pod_capacity, max_available = Autoscaler._calculate_capacity(
            metrics
        )

        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=total_available,
            windowed_available=total_available,
            pod_capacity=pod_capacity,
            max_available=max_available,
            current_replicas=3,
            starting_pods=0,
        )

        mock_scale_down.assert_not_called()

    async def test_narrowest_reporter_at_index_zero_no_longer_reaches_scale_down(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # The same success criterion where the suppression guard cannot mask
        # it: mid-rollout the narrow old-capacity pod sorts first, so the old
        # metrics[0] rule would have priced a deletion at 80 and scaled down at
        # a deadband of 110. The max rule prices it at the widest pod's 720,
        # and 280 available is nowhere near the resulting deadband of 750.
        mock_scale_down = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_down", mock_scale_down)
        metrics = [
            make_metrics(1, 0, 80),
            make_metrics(2, 620, 720),
            make_metrics(3, 620, 720),
        ]
        total_available, pod_capacity, max_available = Autoscaler._calculate_capacity(
            metrics
        )

        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=total_available,
            windowed_available=total_available,
            pod_capacity=pod_capacity,
            max_available=max_available,
            current_replicas=3,
            starting_pods=0,
        )

        mock_scale_down.assert_not_called()

    async def test_sole_zero_capacity_reporter_does_not_reach_scale_down(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # With every reporter at zero capacity the deadband term vanishes, so
        # what actually keeps this safe is that total_available collapses with
        # it and the scale-UP branch claims the decision first.
        mock_scale_up = AsyncMock()
        mock_scale_down = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_up", mock_scale_up)
        mocker.patch.object(autoscaler, "_try_scale_down", mock_scale_down)
        total_available, pod_capacity, max_available = Autoscaler._calculate_capacity(
            [make_metrics(1, 0, 0)]
        )

        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=total_available,
            windowed_available=total_available,
            pod_capacity=pod_capacity,
            max_available=max_available,
            current_replicas=3,
            starting_pods=0,
        )

        mock_scale_down.assert_not_called()

    async def test_unknown_pod_capacity_suppresses_scale_down(
        self, autoscaler, mocker, mock_settings, cleanup_autoscaler
    ):
        # Defense in depth: _calculate_capacity cannot produce this pair (an
        # all-zero fleet also has total_available <= 0 and takes the scale-up
        # branch), so only a direct call reaches the guard.
        mock_scale_down = AsyncMock()
        mocker.patch.object(autoscaler, "_try_scale_down", mock_scale_down)

        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=200,
            windowed_available=200,
            pod_capacity=0,
            max_available=80,
            current_replicas=5,
            starting_pods=0,
        )

        mock_scale_down.assert_not_called()

    async def test_unknown_pod_capacity_warns(
        self,
        autoscaler,
        mocker,
        mock_settings,
        cleanup_autoscaler,
        real_get_logger,
        caplog,
    ):
        # The operator's only visibility into a suppressed scale-down. The
        # record is a WARNING, so the default capture level already sees it
        # once real_get_logger has put caplog's handler on the real root.
        mocker.patch.object(autoscaler, "_try_scale_down", AsyncMock())

        await autoscaler._make_scaling_decision(
            now=time.time(),
            total_available=200,
            windowed_available=200,
            pod_capacity=0,
            max_available=80,
            current_replicas=5,
            starting_pods=0,
        )

        assert (
            "Suppressing scale-down: no reporter published a usable pod" in caplog.text
        )
