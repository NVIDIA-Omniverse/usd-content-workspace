# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The observability switches, read as the service reads a bool."""

import shutil
from typing import NamedTuple

import pytest
from notification_common.config.common_settings import CommonSettings

from app.config.settings import Settings
from tests.helm.conftest import (
    ALL_SIGNALS_ON,
    LEGACY_TELEMETRY_ON,
    METRICS_ENDPOINT,
    METRICS_ON,
    TRACING_ENDPOINT,
    TRACING_ON,
    use_as_environment,
)
from tests.helm.observability_render import (
    AUTOSCALER,
    CONFIGMAP,
    ENV_ACCESS_LOG_ENABLED,
    ENV_ACCESS_LOG_HEADERS,
    ENV_METRICS_ENABLED,
    ENV_METRICS_ENDPOINT,
    ENV_STRUCTURED_LOGGING,
    ENV_TELEMETRY_ENABLED,
    ENV_TRACE_SAMPLING_RATIO,
    ENV_TRACING_ENABLED,
    ENV_TRACING_ENDPOINT,
    HOOK_JOB,
    SURFACES,
    configmap,
    render_chart,
    render_error,
    surface_env,
)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


class Switch(NamedTuple):
    """
    One observability switch: its env var and field, the surfaces its row
    renders on, the `--set` values that make its own row render whichever
    way it reads (`context`), and the rows that render only while it reads
    as true (`gated`).
    """

    key: str
    env: str
    field: str
    surfaces: tuple[str, ...]
    context: tuple[str, ...]
    gated: tuple[str, ...]


SWITCHES = {
    "tracing": Switch(
        key="observability.tracing.enabled",
        env=ENV_TRACING_ENABLED,
        field="tracing_enabled",
        surfaces=(CONFIGMAP,),
        # Metrics on keeps the flag rows rendered while tracing reads false,
        # and the endpoint lets the render succeed while it reads true.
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
        surfaces=(CONFIGMAP,),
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
        surfaces=(CONFIGMAP,),
        context=(),
        # The operation-filter rows are not gated: they render whenever their
        # list is set (test_observability_operations.py).
        gated=(ENV_ACCESS_LOG_HEADERS,),
    ),
    "structured": Switch(
        key="observability.logging.structured.enabled",
        env=ENV_STRUCTURED_LOGGING,
        field="structured_logging",
        surfaces=SURFACES,
        context=(),
        gated=(),
    ),
}

# The settings class that reads a switch's row on each surface.
SURFACE_SETTINGS = {
    CONFIGMAP: Settings,
    AUTOSCALER: CommonSettings,
    HOOK_JOB: CommonSettings,
}

# Every spelling pydantic reads as a bool, lower-case, and what it reads.
LOWER_CASE_SPELLINGS = [
    *((text, True) for text in ("true", "1", "yes", "on", "t", "y")),
    *((text, False) for text in ("false", "0", "no", "off", "f", "n")),
]

# The same spellings in other cases, which pydantic reads alike. `--set` would
# turn a mixed-case "TRUE" or "False" into a YAML boolean, so these are quoted.
OTHER_CASE_SPELLINGS = [
    *((text, True) for text in ("TRUE", "Yes", "On", "T", "Y")),
    *((text, False) for text in ("False", "NO", "Off", "F", "N")),
]

# Each accepted spelling, quoted (--set-string) and, in lower case, not
# (--set, which reads true, false, 1 and 0 as a YAML boolean or number and
# every other spelling as a string).
SPELLINGS = [
    *(("quoted", text, enabled) for text, enabled in LOWER_CASE_SPELLINGS),
    *(("quoted", text, enabled) for text, enabled in OTHER_CASE_SPELLINGS),
    *(("unquoted", text, enabled) for text, enabled in LOWER_CASE_SPELLINGS),
]

SWITCH_SPELLINGS = [
    pytest.param(switch, mode, text, enabled, id=f"{name}-{mode}-{text}")
    for name, switch in SWITCHES.items()
    for mode, text, enabled in SPELLINGS
]

SWITCH_SURFACE_SPELLINGS = [
    pytest.param(
        switch, surface, mode, text, enabled, id=f"{name}@{surface}-{mode}-{text}"
    )
    for name, switch in SWITCHES.items()
    for surface in switch.surfaces
    for mode, text, enabled in SPELLINGS
]


def _switch_env(switch: Switch, mode: str, text: str) -> dict:
    """Each surface's env with the switch set to ``text``, quoted or not."""
    setting = f"{switch.key}={text}"
    if mode == "quoted":
        return surface_env(switch.context, (setting,))
    return surface_env((*switch.context, setting))


def _switch_refusal(key: str, given: str) -> str:
    """The render error for a switch value the service cannot read."""
    return f'{key} must be true or false (got "{given}")'


class TestObservabilitySwitchSpellings:
    """
    A switch reads its value the way the service does: true and false, and
    1, yes, on, t and y, or 0, no, off, f and n, in any case, quoted or not.
    Its row renders the value as given, on every surface the row reaches, and
    the rows it decides render only while it reads as true.
    """

    @pytest.mark.parametrize(
        "switch, surface, mode, text, enabled", SWITCH_SURFACE_SPELLINGS
    )
    def test_the_row_renders_the_value_as_given(
        self, switch, surface, mode, text, enabled
    ):
        assert _switch_env(switch, mode, text)[surface][switch.env] == text

    @pytest.mark.parametrize(
        "switch, surface, mode, text, enabled", SWITCH_SURFACE_SPELLINGS
    )
    def test_the_row_loads_as_the_service_reads_it(
        self, monkeypatch, switch, surface, mode, text, enabled
    ):
        use_as_environment(monkeypatch, _switch_env(switch, mode, text)[surface])

        assert getattr(SURFACE_SETTINGS[surface](), switch.field) is enabled

    @pytest.mark.parametrize(
        "switch, mode, text, enabled",
        [p for p in SWITCH_SPELLINGS if p.values[0].gated],
    )
    def test_the_gated_rows_follow_what_the_service_reads(
        self, switch, mode, text, enabled
    ):
        data = _switch_env(switch, mode, text)[CONFIGMAP]

        assert [env in data for env in switch.gated] == [enabled] * len(switch.gated)


class TestObservabilitySwitchRefusals:
    """
    A switch value the service could not read as a bool fails the render,
    naming the key and quoting the value, so the rows the switch decides never
    disagree with what the service does.
    """

    @pytest.mark.parametrize("switch", list(SWITCHES.values()), ids=list(SWITCHES))
    @pytest.mark.parametrize(
        "set_values, set_strings, given",
        [
            pytest.param((), ("maybe",), "maybe", id="unreadable"),
            pytest.param((), (" ",), " ", id="whitespace"),
            # pydantic does not trim, so a padded spelling is refused too.
            pytest.param((), (" true",), " true", id="padded"),
            pytest.param(("2",), (), "2", id="number"),
        ],
    )
    def test_an_unreadable_value_fails_the_render(
        self, switch, set_values, set_strings, given
    ):
        error = render_error(
            tuple(f"{switch.key}={value}" for value in set_values),
            tuple(f"{switch.key}={value}" for value in set_strings),
        )

        assert _switch_refusal(switch.key, given) in error

    @pytest.mark.parametrize("switch", list(SWITCHES.values()), ids=list(SWITCHES))
    @pytest.mark.parametrize("value", ["[true]", '{"on": true}'], ids=["list", "map"])
    def test_a_collection_fails_the_render(self, switch, value):
        error = render_error(set_json=(f"{switch.key}={value}",))

        assert f"{switch.key} must be true or false" in error


EMPTY_SWITCH_VALUES = [
    pytest.param((), ("",), id="empty"),
    pytest.param(("null",), (), id="null"),
]


def _empty_switch_env(switch: Switch, set_values, set_strings) -> dict:
    """Each surface's env with the switch set empty or null."""
    return surface_env(
        (*switch.context, *(f"{switch.key}={v}" for v in set_values)),
        tuple(f"{switch.key}={v}" for v in set_strings),
    )


class TestEmptyObservabilitySwitch:
    """
    An empty switch counts as false, as an absent or null one does, and its
    row renders "false" on every surface it reaches, because the service
    cannot read an empty string as a bool.
    """

    @pytest.mark.parametrize("set_values, set_strings", EMPTY_SWITCH_VALUES)
    @pytest.mark.parametrize(
        "switch, surface",
        [
            pytest.param(switch, surface, id=f"{name}@{surface}")
            for name, switch in SWITCHES.items()
            for surface in switch.surfaces
        ],
    )
    def test_the_row_renders_false(self, switch, surface, set_values, set_strings):
        env = _empty_switch_env(switch, set_values, set_strings)[surface]

        assert env[switch.env] == "false"

    @pytest.mark.parametrize("set_values, set_strings", EMPTY_SWITCH_VALUES)
    @pytest.mark.parametrize(
        "switch",
        [s for s in SWITCHES.values() if s.gated],
        ids=[name for name, s in SWITCHES.items() if s.gated],
    )
    def test_the_gated_rows_are_off(self, switch, set_values, set_strings):
        data = _empty_switch_env(switch, set_values, set_strings)[CONFIGMAP]

        assert [env in data for env in switch.gated] == [False] * len(switch.gated)

    @pytest.mark.parametrize("name", list(SWITCHES))
    def test_an_empty_switch_loads_as_off(self, monkeypatch, name):
        switch = SWITCHES[name]
        use_as_environment(monkeypatch, _empty_switch_env(switch, (), ("",))[CONFIGMAP])

        assert getattr(Settings(), switch.field) is False

    def test_an_empty_log_format_switch_changes_no_other_row(self):
        """Guards the whole ConfigMap, beyond the log-format row itself."""
        key = SWITCHES["structured"].key

        assert configmap((), (f"{key}=",)) == configmap((f"{key}=false",))


# The settings ConfigMap's document in a render of the whole chart.
SETTINGS_CONFIGMAP_SOURCE = (
    "# Source: event-consumer-service/templates/settings-configmap.yaml"
)

# Phrases of the template comment that brings the log-format switch under the
# switch rules. The comment is a template comment, so it never renders; a
# YAML comment inside `data:` would render into the ConfigMap, and with it
# into the checksum that rolls the service pods.
LOG_FORMAT_COMMENT_PHRASES = ("log-format switch", "refused or accepted alike")


def _settings_configmap_text(set_values=(), set_strings=()) -> str:
    """The settings ConfigMap's rendered text, comments included."""
    [document] = [
        d
        for d in render_chart(set_values, set_strings).split("\n---\n")
        if SETTINGS_CONFIGMAP_SOURCE in d
    ]
    return document


class TestLogFormatCommentDoesNotRender:
    """
    The note on how the log-format switch is read is a template comment: no
    render of the settings ConfigMap carries it, whatever the switch is set to.
    """

    @pytest.mark.parametrize("phrase", LOG_FORMAT_COMMENT_PHRASES)
    @pytest.mark.parametrize(
        "set_values, set_strings",
        [
            pytest.param((), (), id="default"),
            pytest.param(
                ("observability.logging.structured.enabled=true",), (), id="true"
            ),
            pytest.param(
                (), ("observability.logging.structured.enabled=",), id="empty"
            ),
            pytest.param(
                (), ("observability.logging.structured.enabled=Off",), id="quoted"
            ),
            pytest.param(ALL_SIGNALS_ON, (), id="all-signals-on"),
        ],
    )
    def test_the_comment_is_not_in_the_configmap(self, set_values, set_strings, phrase):
        text = _settings_configmap_text(set_values, set_strings)

        assert phrase not in text

    def test_the_configmap_text_is_found(self):
        # Shows the check above reads the ConfigMap, not an empty string.
        assert "OMNI_EVENTS_STRUCTURED_LOGGING" in _settings_configmap_text()


class TestSignalSwitchReadAsFalseLeavesTheLegacyBlock:
    """
    A tracing or metrics switch the service reads as false (empty, or a quoted
    "false") renders exactly as a boolean false does. With the other signal
    off too, that is the legacy branch, which the deprecated `telemetry` block
    decides: Go template truthiness would read the quoted value as on and
    drop the block.
    """

    @pytest.mark.parametrize("value", ["", "false", "0", "Off"])
    @pytest.mark.parametrize("name", ["tracing", "metrics"])
    @pytest.mark.parametrize(
        "set_values", [(), LEGACY_TELEMETRY_ON], ids=["default", "legacy-on"]
    )
    def test_renders_as_a_boolean_false(self, set_values, name, value):
        key = SWITCHES[name].key
        data = configmap(set_values, (f"{key}={value}",))

        assert data == configmap((*set_values, f"{key}=false"))

    @pytest.mark.parametrize("value", ["", "false"])
    @pytest.mark.parametrize("name", ["tracing", "metrics"])
    def test_the_telemetry_block_stays_in_charge(self, name, value):
        data = configmap(LEGACY_TELEMETRY_ON, (f"{SWITCHES[name].key}={value}",))

        assert data[ENV_TELEMETRY_ENABLED] == "true"


class TestSignalSwitchSpellingsAndTheEndpointCheck:
    """The endpoint check reads a signal's switch as the service does."""

    @pytest.mark.parametrize(
        "name, spelling", [("tracing", "TRUE"), ("metrics", "Yes")]
    )
    def test_a_mixed_case_true_without_an_endpoint_fails(self, name, spelling):
        error = render_error((), (f"{SWITCHES[name].key}={spelling}",))

        assert (
            f"observability.{name}.endpoint.grpc must be set when "
            f"observability.{name}.enabled is true" in error
        )

    @pytest.mark.parametrize(
        "name, spelling, other_signal_on",
        [("tracing", "Off", METRICS_ON), ("metrics", "N", TRACING_ON)],
        ids=["tracing", "metrics"],
    )
    def test_a_false_spelling_without_an_endpoint_renders(
        self, name, spelling, other_signal_on
    ):
        # A quoted false is not an enabled signal, so it needs no endpoint; the
        # other signal keeps the flag rows rendered.
        switch = SWITCHES[name]
        data = configmap(other_signal_on, (f"{switch.key}={spelling}",))

        assert data[switch.env] == spelling
