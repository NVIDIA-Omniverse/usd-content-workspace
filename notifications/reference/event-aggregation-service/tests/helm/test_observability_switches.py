# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The switches of the chart's `observability` block.

The tracing, metrics, access-records and log-format switches are read as the
service reads a bool: an empty one as false, any other unreadable one
refused.
"""

from typing import NamedTuple

import pytest

from app.config.settings import Settings
from tests.helm.conftest import (
    ENV_ACCESS_LOG_ENABLED,
    ENV_ACCESS_LOG_HEADERS,
    ENV_METRICS_ENABLED,
    ENV_METRICS_ENDPOINT,
    ENV_STRUCTURED_LOGGING,
    ENV_TRACE_SAMPLING_RATIO,
    ENV_TRACING_ENABLED,
    ENV_TRACING_ENDPOINT,
    LEGACY_TELEMETRY_ON,
    METRICS_ENDPOINT,
    METRICS_ON,
    TRACING_ENDPOINT,
    TRACING_ON,
    apply_rendered_data,
    render_error,
    requires_helm,
    settings_data,
)


class Switch(NamedTuple):
    """One observability switch, and the rows it decides, if any.

    `context` holds the `--set` values that make the switch's own row render
    whichever way the switch reads; `gated` names the rows that render only
    while it reads as true, and is empty for a switch that decides no rows.
    """

    key: str
    env: str
    field: str
    context: tuple[str, ...]
    gated: tuple[str, ...]


SWITCHES = {
    "tracing": Switch(
        key="observability.tracing.enabled",
        env=ENV_TRACING_ENABLED,
        field="tracing_enabled",
        # Metrics on keeps the flag rows rendered while tracing reads false.
        context=(
            *METRICS_ON,
            f"observability.tracing.endpoint.grpc={TRACING_ENDPOINT}",
        ),
        gated=(ENV_TRACING_ENDPOINT, ENV_TRACE_SAMPLING_RATIO),
    ),
    "metrics": Switch(
        key="observability.metrics.enabled",
        env=ENV_METRICS_ENABLED,
        field="metrics_enabled",
        context=(
            *TRACING_ON,
            f"observability.metrics.endpoint.grpc={METRICS_ENDPOINT}",
        ),
        gated=(ENV_METRICS_ENDPOINT,),
    ),
    "access": Switch(
        key="observability.logging.access.enabled",
        env=ENV_ACCESS_LOG_ENABLED,
        field="access_log_enabled",
        context=(),
        gated=(ENV_ACCESS_LOG_HEADERS,),
    ),
    # The log-format switch decides no rows; it is read under the same rules so
    # that the service never receives a value it would refuse at startup.
    "structured": Switch(
        key="observability.logging.structured.enabled",
        env=ENV_STRUCTURED_LOGGING,
        field="structured_logging",
        context=(),
        gated=(),
    ),
}

# The switches that decide rows. A gating test over any other switch would
# compare two empty lists.
GATING_SWITCHES = [name for name, switch in SWITCHES.items() if switch.gated]

# Quoted spellings the service reads as a bool, per switch: a true and a false
# spelled other than as the lowercase true and false, and the quoted "false" and
# "0" that Go template truthiness would read as true.
READABLE_SPELLINGS = {
    "tracing": [("TRUE", True), ("Off", False), ("false", False), ("0", False)],
    "metrics": [("Yes", True), ("N", False), ("false", False), ("0", False)],
    "access": [("On", True), ("F", False), ("false", False), ("0", False)],
    "structured": [("1", True), ("FALSE", False), ("false", False), ("0", False)],
}


def _spelling_params(names: list[str]) -> list:
    """One param per readable spelling of each named switch."""
    return [
        pytest.param(SWITCHES[name], value, enabled, id=f"{name}={value}")
        for name in names
        for value, enabled in READABLE_SPELLINGS[name]
    ]


SPELLING_PARAMS = _spelling_params(list(READABLE_SPELLINGS))
GATING_SPELLING_PARAMS = _spelling_params(GATING_SWITCHES)


def _switch_data(switch: Switch, value: str) -> dict:
    """The ConfigMap data with the switch set to the quoted value."""
    return settings_data(*switch.context, set_string=(f"{switch.key}={value}",))


def _switch_message(key: str) -> str:
    """The start of the render error for a switch the service cannot read."""
    return f"{key} must be true or false"


@requires_helm
class TestObservabilitySwitchSpellings:
    """A switch reads a quoted value the way the service does: any case, and
    1, yes, on, t and y, or 0, no, off, f and n, besides true and false."""

    @pytest.mark.parametrize(("switch", "value", "enabled"), SPELLING_PARAMS)
    def test_row_renders_the_value_as_given(self, switch, value, enabled):
        assert _switch_data(switch, value)[switch.env] == value

    @pytest.mark.parametrize(("switch", "value", "enabled"), GATING_SPELLING_PARAMS)
    def test_gates_its_rows_by_what_the_service_reads(self, switch, value, enabled):
        data = _switch_data(switch, value)

        assert [env in data for env in switch.gated] == [enabled] * len(switch.gated)

    @pytest.mark.parametrize(("switch", "value", "enabled"), SPELLING_PARAMS)
    def test_loads_into_the_settings(self, monkeypatch, switch, value, enabled):
        apply_rendered_data(
            monkeypatch, *switch.context, set_string=(f"{switch.key}={value}",)
        )

        assert getattr(Settings(), switch.field) is enabled


@requires_helm
class TestObservabilitySwitchRefusals:
    """A switch value the service could not read as a bool fails the render,
    naming the key, so the rows the switch decides never disagree with what
    the service does, and the service never receives a value it would refuse
    at startup."""

    @pytest.mark.parametrize("switch", list(SWITCHES.values()), ids=list(SWITCHES))
    @pytest.mark.parametrize(
        ("extra_set", "set_string", "given"),
        [
            pytest.param((), ("maybe",), "maybe", id="unreadable"),
            pytest.param((), (" ",), " ", id="whitespace"),
            # pydantic does not trim, so a padded spelling is refused too.
            pytest.param((), (" true",), " true", id="padded"),
            pytest.param(("2",), (), "2", id="number"),
        ],
    )
    def test_unreadable_value_fails_render(self, switch, extra_set, set_string, given):
        error = render_error(
            *(f"{switch.key}={value}" for value in extra_set),
            set_string=tuple(f"{switch.key}={value}" for value in set_string),
        )

        assert f'{_switch_message(switch.key)} (got "{given}")' in error

    @pytest.mark.parametrize("value", ["[true]", '{"on": true}'], ids=["list", "map"])
    def test_collection_fails_render(self, value):
        key = SWITCHES["tracing"].key

        assert _switch_message(key) in render_error(set_json=(f"{key}={value}",))


@requires_helm
class TestEmptyObservabilitySwitch:
    """An empty switch counts as false, as an absent or null one does, and its
    row renders "false", because the service cannot read an empty string.

    A quoted "false" signal renders exactly as a boolean false too, so with the
    other signal off it leaves the deprecated `telemetry` block in charge.
    """

    @pytest.mark.parametrize("value", ["", "false"], ids=["empty", "quoted-false"])
    @pytest.mark.parametrize("name", ["tracing", "metrics"])
    @pytest.mark.parametrize(
        "values", [(), LEGACY_TELEMETRY_ON], ids=["default", "legacy-on"]
    )
    def test_signal_renders_as_a_boolean_false(self, name, values, value):
        # With the other signal off, this is the legacy telemetry branch, which
        # the deprecated `telemetry` block decides.
        key = SWITCHES[name].key
        data = settings_data(*values, set_string=(f"{key}={value}",))

        assert data == settings_data(*values, f"{key}=false")

    def test_log_format_renders_as_a_boolean_false(self):
        """Guards against an empty log-format value changing any other row."""
        key = SWITCHES["structured"].key
        data = settings_data(set_string=(f"{key}=",))

        assert data == settings_data(f"{key}=false")

    @pytest.mark.parametrize("name", list(SWITCHES))
    def test_row_renders_false(self, name):
        switch = SWITCHES[name]

        assert _switch_data(switch, "")[switch.env] == "false"

    @pytest.mark.parametrize("name", GATING_SWITCHES)
    def test_gates_off_its_rows(self, name):
        switch = SWITCHES[name]
        data = _switch_data(switch, "")

        assert [env in data for env in switch.gated] == [False] * len(switch.gated)

    def test_empty_signal_loads_as_off(self, monkeypatch):
        switch = SWITCHES["tracing"]
        apply_rendered_data(
            monkeypatch, *switch.context, set_string=(f"{switch.key}=",)
        )

        assert Settings().tracing_enabled is False
