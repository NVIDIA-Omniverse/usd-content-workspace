# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Which observability rows each signal combination renders."""

import shutil

import pytest
from notification_common.config.common_settings import CommonSettings

from tests.helm.conftest import (
    LEGACY_TELEMETRY_ON,
    METRICS_ENDPOINT,
    METRICS_ON,
    SETTINGS_ENV_PREFIX,
    TRACING_ENDPOINT,
    TRACING_ON,
    use_as_environment,
)
from tests.helm.observability_render import (
    ENV_METRICS_ENABLED,
    ENV_METRICS_ENDPOINT,
    ENV_TELEMETRY_ENABLED,
    ENV_TRACE_SAMPLING_RATIO,
    ENV_TRACING_ENABLED,
    ENV_TRACING_ENDPOINT,
    RENDERS,
    configmap,
    render_chart,
    render_error,
)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)

# The env var of the OTLP logs endpoint the library no longer reads, spelled
# out rather than built from a field name, because the field is gone.
ENV_LOGS_ENDPOINT = f"{SETTINGS_ENV_PREFIX}OTLP_LOGS_ENDPOINT"


class TestSignalRows:
    """Which observability rows each signal combination renders."""

    @pytest.mark.parametrize(
        "set_values, endpoint",
        [
            pytest.param(
                (f"observability.tracing.endpoint.grpc={TRACING_ENDPOINT}",),
                TRACING_ENDPOINT,
                id="default-tracing",
            ),
            pytest.param(
                (f"observability.metrics.endpoint.grpc={METRICS_ENDPOINT}",),
                METRICS_ENDPOINT,
                id="default-metrics",
            ),
            pytest.param(
                (
                    *METRICS_ON,
                    f"observability.tracing.endpoint.grpc={TRACING_ENDPOINT}",
                ),
                TRACING_ENDPOINT,
                id="metrics-only-tracing",
            ),
            pytest.param(
                (
                    *TRACING_ON,
                    f"observability.metrics.endpoint.grpc={METRICS_ENDPOINT}",
                ),
                METRICS_ENDPOINT,
                id="tracing-only-metrics",
            ),
        ],
    )
    def test_an_endpoint_does_not_render_while_its_signal_is_off(
        self, set_values, endpoint
    ):
        # The endpoint is set but its signal is off; the default render's
        # endpoint rows are the deprecated block's.
        assert endpoint not in configmap(set_values).values()

    @pytest.mark.parametrize("render", ["default", "metrics-only"])
    def test_no_sampling_ratio_without_tracing(self, render):
        assert ENV_TRACE_SAMPLING_RATIO not in configmap(RENDERS[render])

    def test_metrics_only_renders_no_tracing_endpoint_row(self):
        assert ENV_TRACING_ENDPOINT not in configmap(METRICS_ON)

    def test_tracing_only_renders_no_metrics_endpoint_row(self):
        assert ENV_METRICS_ENDPOINT not in configmap(TRACING_ON)

    @pytest.mark.parametrize("render", ["metrics-only", "tracing-only"])
    def test_one_signal_renders_both_flag_rows(self, render):
        data = configmap(RENDERS[render])

        assert {ENV_TRACING_ENABLED, ENV_METRICS_ENABLED} <= set(data)

    def test_tracing_only_renders_the_default_sampling_ratio(self):
        assert configmap(TRACING_ON)[ENV_TRACE_SAMPLING_RATIO] == "1.0"

    @pytest.mark.parametrize("render", ["metrics-only", "tracing-only"])
    def test_one_signal_renders_no_telemetry_row(self, render):
        assert ENV_TELEMETRY_ENABLED not in configmap(RENDERS[render])


class TestDeprecatedTelemetryBlock:
    """The `telemetry` block applies only while both observability signals are off."""

    @pytest.mark.parametrize("render", ["default", "legacy-on"])
    @pytest.mark.parametrize("env", [ENV_TRACING_ENABLED, ENV_METRICS_ENABLED])
    def test_the_legacy_branch_renders_no_signal_flag(self, render, env):
        # The library falls back to the legacy switch only for an unset flag,
        # so a rendered "false" would switch the legacy block off.
        assert env not in configmap(RENDERS[render])

    def test_the_legacy_branch_renders_the_telemetry_switch(self):
        assert configmap(LEGACY_TELEMETRY_ON)[ENV_TELEMETRY_ENABLED] == "true"

    @pytest.mark.parametrize("field", ["tracing_enabled", "metrics_enabled"])
    def test_the_legacy_render_turns_each_signal_on(self, monkeypatch, field):
        use_as_environment(monkeypatch, configmap(LEGACY_TELEMETRY_ON))

        assert getattr(CommonSettings(), field) is True

    def test_the_legacy_render_keeps_the_default_sampler(self):
        assert ENV_TRACE_SAMPLING_RATIO not in configmap(LEGACY_TELEMETRY_ON)

    def test_the_legacy_endpoint_renders_while_both_signals_are_off(self):
        data = configmap(
            (*LEGACY_TELEMETRY_ON, "telemetry.otlp_tracing_endpoint=legacy:4317")
        )

        assert data[ENV_TRACING_ENDPOINT] == "legacy:4317"

    def test_an_observability_signal_takes_precedence(self):
        data = configmap(
            (
                *LEGACY_TELEMETRY_ON,
                *TRACING_ON,
                "telemetry.otlp_tracing_endpoint=legacy:4317",
            )
        )

        assert data[ENV_TRACING_ENDPOINT] == TRACING_ENDPOINT

    def test_an_observability_signal_drops_the_telemetry_switch(self):
        data = configmap((*LEGACY_TELEMETRY_ON, *METRICS_ON))

        assert ENV_TELEMETRY_ENABLED not in data


# A value written under the removed `endpoint.http` keys, distinctive enough
# that finding it anywhere in a render means the render carries it.
HTTP_ENDPOINT_SENTINEL = "http://http-endpoint-sentinel:4318"
HTTP_ENDPOINT_VALUES = (
    f"observability.tracing.endpoint.http={HTTP_ENDPOINT_SENTINEL}",
    f"observability.metrics.endpoint.http={HTTP_ENDPOINT_SENTINEL}",
)


@pytest.mark.parametrize("render", list(RENDERS))
class TestNoLogsEndpoint:
    """Logs go to stdout only: no render exports them or keeps a dead key."""

    def test_no_logs_endpoint_row(self, render):
        assert ENV_LOGS_ENDPOINT not in configmap(RENDERS[render])

    def test_a_leftover_logs_endpoint_value_renders_nothing(self, render):
        output = render_chart(
            (*RENDERS[render], f"telemetry.otlp_logs_endpoint={HTTP_ENDPOINT_SENTINEL}")
        )

        assert HTTP_ENDPOINT_SENTINEL not in output

    def test_a_leftover_endpoint_http_value_renders_nothing(self, render):
        output = render_chart((*RENDERS[render], *HTTP_ENDPOINT_VALUES))

        assert HTTP_ENDPOINT_SENTINEL not in output


class TestEnabledSignalNeedsItsEndpoint:
    """An enabled signal without its endpoint fails the render."""

    def test_tracing_without_an_endpoint_fails(self):
        error = render_error(("observability.tracing.enabled=true",))

        assert (
            "observability.tracing.endpoint.grpc must be set when "
            "observability.tracing.enabled is true" in error
        )

    def test_metrics_without_an_endpoint_fails(self):
        error = render_error(("observability.metrics.enabled=true",))

        assert (
            "observability.metrics.endpoint.grpc must be set when "
            "observability.metrics.enabled is true" in error
        )
