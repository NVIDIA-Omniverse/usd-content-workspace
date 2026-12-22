# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import time

import pytest

from notification_common.config import logging_config
from notification_common.config.common_settings import common_settings
from notification_common.scaler.autoscaler import Autoscaler, run_autoscaler
from notification_common.scaler.scaler_settings import scaler_settings
from tests.scaler.autoscaler.conftest import logged_lines


class TestLogStartupConfig:
    """
    The startup banner is the operator's record of what the scaler is actually
    running with, and operators read it back out of Loki when reconstructing
    an incident. Both scale-down suppression tunables have to appear in it,
    with their units, or a timeline cannot tell a correctly-configured refusal
    from a misconfigured one.
    """

    def test_reports_the_scale_down_suppression_tunables(
        self, mock_settings, autoscaler_info_logs
    ):
        Autoscaler._log_startup_config()

        window = scaler_settings.scaler_scale_down_window_seconds
        stabilization = scaler_settings.scaler_post_scale_up_stabilization_seconds
        assert (
            f"scale_down_window={window}s, "
            f"post_scale_up_stabilization={stabilization}s"
        ) in autoscaler_info_logs.text

    def test_a_floor_above_the_ceiling_is_reported_once(
        self, inverted_replica_bounds, autoscaler_info_logs
    ):
        # A cross-field validator would raise at import time and crash the
        # scaler rather than degrade it, so the misconfiguration is reported
        # here instead -- exactly once per process, at startup, not once per
        # poll from the decision path.
        floor, ceiling = inverted_replica_bounds
        autoscaler_info_logs.clear()

        Autoscaler._log_startup_config()

        assert [
            message
            for level, message in logged_lines(autoscaler_info_logs)
            if level == "WARNING"
        ] == [
            f"min_replicas ({floor}) is above max_replicas ({ceiling}); the two "
            f"directions are enforced at different values: upward floor "
            f"enforcement is capped at max_replicas ({ceiling}), while "
            f"scale-down still refuses to shrink below the configured "
            f"min_replicas ({floor}), so the fleet holds wherever it already "
            f"sits within [{ceiling}, {floor}]"
        ]

    @pytest.mark.parametrize("floor, ceiling", [(1, 10), (3, 3)])
    def test_a_floor_not_above_the_ceiling_is_not_warned_about(
        self, mocker, mock_settings, autoscaler_info_logs, floor, ceiling
    ):
        # The banner stays quiet for every configuration that is not actually
        # inverted, so the WARNING above is a real signal rather than noise
        # every scaler emits at startup. Both sides of the boundary are here:
        # the ordinary relationship, and the equal pair a pinned-size
        # deployment (minReplicas == maxReplicas) configures -- which is a
        # legitimate deployment, not a misconfiguration, and would WARN on
        # every startup if the predicate were >= rather than >.
        mocker.patch.object(scaler_settings, "scaler_min_replicas", floor)
        mocker.patch.object(scaler_settings, "scaler_max_replicas", ceiling)
        autoscaler_info_logs.clear()

        Autoscaler._log_startup_config()

        assert not [
            message
            for level, message in logged_lines(autoscaler_info_logs)
            if level == "WARNING"
        ]


class TestGetPollInterval:
    def test_returns_hot_interval_after_recent_scale_up(
        self, autoscaler, mocker, cleanup_autoscaler
    ):
        mocker.patch.object(scaler_settings, "scaler_poll_interval_hot_seconds", 2.0)
        mocker.patch.object(scaler_settings, "scaler_scale_up_cooldown_seconds", 10)
        mocker.patch.object(scaler_settings, "scaler_min_available_capacity", 50)

        autoscaler._last_scale_up_time = time.time()
        autoscaler._last_available_capacity = 200  # High capacity but recent scale

        result = autoscaler._get_poll_interval()

        assert result == 2.0

    def test_returns_hot_interval_when_capacity_low(
        self, autoscaler, mocker, cleanup_autoscaler
    ):
        mocker.patch.object(scaler_settings, "scaler_poll_interval_hot_seconds", 2.0)
        mocker.patch.object(scaler_settings, "scaler_scale_up_cooldown_seconds", 10)
        mocker.patch.object(scaler_settings, "scaler_min_available_capacity", 50)

        autoscaler._last_scale_up_time = 0  # Long ago
        autoscaler._last_available_capacity = 80  # Below 2x min (100)

        result = autoscaler._get_poll_interval()

        assert result == 2.0

    def test_returns_cold_interval_when_stable(
        self, autoscaler, mocker, cleanup_autoscaler
    ):
        mocker.patch.object(scaler_settings, "scaler_poll_interval_cold_seconds", 15.0)
        mocker.patch.object(scaler_settings, "scaler_scale_up_cooldown_seconds", 10)
        mocker.patch.object(scaler_settings, "scaler_min_available_capacity", 50)

        # No recent scale and plenty of capacity
        autoscaler._last_scale_up_time = 0
        autoscaler._last_available_capacity = 200  # Above 2x min (100)

        result = autoscaler._get_poll_interval()

        assert result == 15.0

    @pytest.mark.asyncio
    async def test_returns_cold_interval_for_freshly_constructed_instance(
        self, new_autoscaler, mocker
    ):
        # Arming the scale-DOWN cooldown from process start left the poll
        # interval alone: _get_poll_interval reads _last_scale_up_time, which
        # still initializes to 0, so a fresh scaler with ample capacity starts
        # out polling cold exactly as before.
        mocker.patch.object(scaler_settings, "scaler_poll_interval_cold_seconds", 15.0)
        mocker.patch.object(scaler_settings, "scaler_scale_up_cooldown_seconds", 10)
        mocker.patch.object(scaler_settings, "scaler_min_available_capacity", 50)
        autoscaler = new_autoscaler()
        autoscaler._last_available_capacity = 200  # Above 2x min (100)

        result = autoscaler._get_poll_interval()

        assert result == 15.0


class TestRunAutoscaler:
    @pytest.fixture(autouse=True)
    def no_root_handler(self, mock_basic_config):
        """Keep run_autoscaler from installing a real handler on root."""

    @pytest.fixture
    def stop_after_logging(self, mocker):
        # run_autoscaler configures logging first and then raises ValueError on
        # an unset target deployment, before it builds an Autoscaler.
        mocker.patch.object(scaler_settings, "scaler_target_deployment", "")

    @pytest.fixture
    def scaler_formatter(self, mocker, mock_basic_config, stop_after_logging):
        """Run run_autoscaler with only basicConfig mocked and return the
        formatter of the handler it would install on root."""

        async def run(structured, tracing_enabled):
            mocker.patch.object(common_settings, "structured_logging", structured)
            mocker.patch.object(common_settings, "tracing_enabled", tracing_enabled)
            with pytest.raises(ValueError):
                await run_autoscaler()
            (handler,) = mock_basic_config.call_args.kwargs["handlers"]
            return handler.formatter

        return run

    def test_raises_error_when_deployment_not_set(self, mocker):
        mocker.patch.object(scaler_settings, "scaler_target_deployment", "")

        with pytest.raises(ValueError) as exc:
            import asyncio

            asyncio.get_event_loop().run_until_complete(run_autoscaler())

        assert "OMNI_EVENTS_SCALER_TARGET_DEPLOYMENT must be set" in str(exc.value)

    def test_raises_error_when_min_capacity_is_zero(self, mocker):
        mocker.patch.object(scaler_settings, "scaler_target_deployment", "test")
        mocker.patch.object(scaler_settings, "scaler_min_available_capacity", 0)

        with pytest.raises(ValueError) as exc:
            import asyncio

            asyncio.get_event_loop().run_until_complete(run_autoscaler())

        assert "OMNI_EVENTS_SCALER_MIN_AVAILABLE_CAPACITY must be at least 1" in str(
            exc.value
        )

    @pytest.mark.asyncio
    async def test_configures_logging_at_the_scaler_level_without_trace_context(
        self, mocker, stop_after_logging
    ):
        mocker.patch.object(scaler_settings, "scaler_log_level", "WARNING")
        configure_logging = mocker.patch.object(logging_config, "configure_logging")

        with pytest.raises(ValueError):
            await run_autoscaler()

        configure_logging.assert_called_once_with(level="WARNING", trace_context=False)

    @pytest.mark.asyncio
    async def test_writes_json_lines_with_structured_logging(
        self, scaler_formatter, make_record
    ):
        formatter = await scaler_formatter(structured=True, tracing_enabled=False)

        assert json.loads(formatter.format(make_record()))["message"] == "message"

    @pytest.mark.asyncio
    async def test_writes_text_lines_without_a_trace_prefix_even_with_tracing_on(
        self, scaler_formatter, make_record
    ):
        # The scaler never instruments logging, so a tracing flag inherited
        # from its environment must not put [trace_id=0 span_id=0] on its lines.
        formatter = await scaler_formatter(structured=False, tracing_enabled=True)
        record = make_record()

        assert formatter.format(record) == f"{record.asctime} - INFO:test:message"
