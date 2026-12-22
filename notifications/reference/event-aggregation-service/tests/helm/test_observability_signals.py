# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The signal rows of the chart's `observability` block, and the deprecated
`telemetry` block.

Each endpoint renders only under its own signal, the deprecated `telemetry`
block applies only while both signals are off, no render carries a logs
endpoint, and an enabled signal without an endpoint fails the render.
"""

import pytest

from app.config.settings import Settings
from tests.helm.conftest import (
    ALL_SIGNALS_ON,
    CHART_VALUES,
    ENV_METRICS_ENABLED,
    ENV_METRICS_ENDPOINT,
    ENV_PREFIX,
    ENV_TELEMETRY_ENABLED,
    ENV_TRACING_ENABLED,
    ENV_TRACING_ENDPOINT,
    LEGACY_TELEMETRY_ON,
    METRICS_ON,
    TRACING_ON,
    apply_rendered_data,
    render_error,
    requires_helm,
    settings_data,
)

# The env var of the OTLP logs endpoint the library no longer reads. It is
# spelled out rather than built from a field name, because the field is gone.
ENV_LOGS_ENDPOINT = f"{ENV_PREFIX}OTLP_LOGS_ENDPOINT"


@requires_helm
class TestSignalRows:
    """Each endpoint row renders only under its own signal, and the flags only
    while a signal is on.

    The chart once let each unset endpoint borrow the other signal's, to feed
    the library's logs exporter. That exporter is gone, so an endpoint row now
    follows its own signal alone. The two signal flag rows stay out of the
    deprecated `telemetry` branch.
    """

    @pytest.mark.parametrize(
        ("values", "env"),
        [(METRICS_ON, ENV_TRACING_ENDPOINT), (TRACING_ON, ENV_METRICS_ENDPOINT)],
        ids=["metrics-only", "tracing-only"],
    )
    def test_render_carries_no_endpoint_for_the_off_signal(self, values, env):
        assert env not in settings_data(*values)

    @pytest.mark.parametrize("env", [ENV_TRACING_ENABLED, ENV_METRICS_ENABLED])
    @pytest.mark.parametrize(
        "values", [(), LEGACY_TELEMETRY_ON], ids=["default", "legacy-on"]
    )
    def test_legacy_branch_carries_no_signal_flag(self, env, values):
        # The library falls back to the telemetry switch only for a signal
        # flag that is unset, so a "false" row here would switch the legacy
        # block off.
        assert env not in settings_data(*values)


@requires_helm
class TestLegacyTelemetryBlock:
    """The deprecated `telemetry` block applies only while both signals are off."""

    def test_default_render_carries_the_telemetry_switch(self, default_data):
        assert default_data[ENV_TELEMETRY_ENABLED] == "false"

    @pytest.mark.parametrize(
        ("key", "env"),
        [
            ("otlp_tracing_endpoint", ENV_TRACING_ENDPOINT),
            ("otlp_metrics_endpoint", ENV_METRICS_ENDPOINT),
        ],
        ids=["tracing", "metrics"],
    )
    def test_default_render_carries_the_telemetry_endpoint(
        self, default_data, key, env
    ):
        assert default_data[env] == CHART_VALUES["telemetry"][key]

    @pytest.mark.parametrize(
        ("value", "env", "expected"),
        [
            ("telemetry.enabled=true", ENV_TELEMETRY_ENABLED, "true"),
            (
                "telemetry.otlp_tracing_endpoint=legacy-tracing:4317",
                ENV_TRACING_ENDPOINT,
                "legacy-tracing:4317",
            ),
            (
                "telemetry.otlp_metrics_endpoint=legacy-metrics:4317",
                ENV_METRICS_ENDPOINT,
                "legacy-metrics:4317",
            ),
        ],
        ids=["enabled", "tracing-endpoint", "metrics-endpoint"],
    )
    def test_row_follows_its_key(self, value, env, expected):
        assert settings_data(value)[env] == expected

    @pytest.mark.parametrize("field", ["tracing_enabled", "metrics_enabled"])
    def test_switch_turns_on_each_signal(self, monkeypatch, field):
        # Fails if a "false" signal flag row leaks into the legacy branch:
        # the library falls back to the switch only for an unset flag.
        apply_rendered_data(monkeypatch, *LEGACY_TELEMETRY_ON)

        assert getattr(Settings(), field) is True

    def test_leftover_logs_endpoint_renders_nothing(self):
        data = settings_data("telemetry.otlp_logs_endpoint=legacy-logs:4317")

        assert "legacy-logs:4317" not in data.values()

    @pytest.mark.parametrize(
        "values", [TRACING_ON, METRICS_ON], ids=["tracing-on", "metrics-on"]
    )
    def test_signal_on_drops_the_telemetry_switch(self, values):
        data = settings_data(*values, *LEGACY_TELEMETRY_ON)

        assert ENV_TELEMETRY_ENABLED not in data

    @pytest.mark.parametrize(
        ("values", "legacy_endpoint"),
        [
            (TRACING_ON, "telemetry.otlp_metrics_endpoint=legacy-metrics:4317"),
            (METRICS_ON, "telemetry.otlp_tracing_endpoint=legacy-tracing:4317"),
        ],
        ids=["tracing-on", "metrics-on"],
    )
    def test_signal_on_drops_the_telemetry_endpoints(self, values, legacy_endpoint):
        data = settings_data(*values, legacy_endpoint)

        assert legacy_endpoint.split("=", 1)[1] not in data.values()

    @pytest.mark.parametrize(
        ("values", "field"),
        [(TRACING_ON, "metrics_enabled"), (METRICS_ON, "tracing_enabled")],
        ids=["tracing-on", "metrics-on"],
    )
    def test_signal_on_overrides_the_switch_for_the_other_signal(
        self, monkeypatch, values, field
    ):
        # With one observability signal on, the other stays off even though
        # the deprecated switch is on: the block contributes nothing then.
        apply_rendered_data(monkeypatch, *values, *LEGACY_TELEMETRY_ON)

        assert getattr(Settings(), field) is False


# Every branch of the observability rows, and the deprecated block with its
# former logs endpoint still set.
LOGS_ENDPOINT_RENDERS = {
    "default": (),
    "legacy-on": LEGACY_TELEMETRY_ON,
    "legacy-logs-endpoint": (
        *LEGACY_TELEMETRY_ON,
        "telemetry.otlp_logs_endpoint=legacy-logs:4317",
    ),
    "metrics-only": METRICS_ON,
    "tracing-only": TRACING_ON,
    "all-signals-on": ALL_SIGNALS_ON,
}


@requires_helm
class TestNoLogsEndpoint:
    """No render carries the OTLP logs endpoint: logs go to stdout only."""

    @pytest.mark.parametrize(
        "values", list(LOGS_ENDPOINT_RENDERS.values()), ids=list(LOGS_ENDPOINT_RENDERS)
    )
    def test_render_carries_no_logs_endpoint(self, values):
        assert ENV_LOGS_ENDPOINT not in settings_data(*values)


@requires_helm
class TestEnabledSignalWithoutEndpoint:
    """An enabled signal with an empty endpoint fails the render, naming the key.

    The other signal's endpoint does not satisfy the check: each signal needs
    its own.
    """

    @pytest.mark.parametrize(
        ("values", "signal"),
        [
            (("observability.tracing.enabled=true",), "tracing"),
            (("observability.tracing.enabled=true", *METRICS_ON), "tracing"),
            (("observability.metrics.enabled=true",), "metrics"),
            (("observability.metrics.enabled=true", *TRACING_ON), "metrics"),
        ],
        ids=[
            "tracing-alone",
            "tracing-beside-metrics",
            "metrics-alone",
            "metrics-beside-tracing",
        ],
    )
    def test_fails_render(self, values, signal):
        assert _endpoint_message(signal) in render_error(*values)

    @pytest.mark.parametrize(
        ("signal", "spelling"), [("tracing", "TRUE"), ("metrics", "Yes")]
    )
    def test_mixed_case_true_spelling_fails_render(self, signal, spelling):
        # The gate reads the switch as the service does, in any case.
        error = render_error(set_string=(f"observability.{signal}.enabled={spelling}",))

        assert _endpoint_message(signal) in error

    @pytest.mark.parametrize(
        ("signal", "spelling", "other_signal_on", "env"),
        [
            ("tracing", "Off", METRICS_ON, ENV_TRACING_ENABLED),
            ("metrics", "N", TRACING_ON, ENV_METRICS_ENABLED),
        ],
        ids=["tracing", "metrics"],
    )
    def test_false_spelling_without_endpoint_renders(
        self, signal, spelling, other_signal_on, env
    ):
        # A quoted false is not an enabled signal, so it needs no endpoint; the
        # other signal keeps the flag rows rendered.
        data = settings_data(
            *other_signal_on, set_string=(f"observability.{signal}.enabled={spelling}",)
        )

        assert data[env] == spelling


def _endpoint_message(signal: str) -> str:
    """The render error for an enabled signal without its endpoint."""
    return (
        f"observability.{signal}.endpoint.grpc must be set when "
        f"observability.{signal}.enabled is true"
    )
