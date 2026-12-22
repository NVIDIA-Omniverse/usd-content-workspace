# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Helm-template pins for the ten operator settings b.u3b gave a chart value.

Nine render into the settings ConfigMap: seven service settings the
`Settings` singleton reads, and the two gRPC keepalive settings the library's
gRPC server reads from its `CommonSettings` singleton. The tenth, the
autoscaler's metrics-scrape timeout, renders into the autoscaler Deployment's
env list, which `ScalerSettings` reads.

Each setting has the two silent hazards of every chart row: a row that never
renders leaves the setting stuck at its code default, and a misspelled key is
ignored by pydantic-settings. So each is pinned for presence, its code default,
following its own values key, rendering as a YAML string, and resolving through
the settings class that actually reads it.

The keepalive values, the metrics timeout and the autoscaler's two polling
intervals also have render-time guards. Their settings classes refuse the same
values at startup, so a guard turns a typo into a template error instead of a
crash-looping pod. Those guards are pinned here too.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from notification_common.config.common_settings import CommonSettings
from notification_common.scaler.scaler_settings import ScalerSettings
from pydantic import TypeAdapter

from app.config.settings import Settings
from tests.helm.conftest import disable_policy_hook

CHART_PATH = Path(__file__).resolve().parents[2] / "helm" / "event-consumer-service"

SETTINGS_CONFIGMAP_TEMPLATE = "templates/settings-configmap.yaml"
AUTOSCALER_TEMPLATE = "templates/autoscaler-deployment.yaml"

# (env var, values key, settings class whose singleton reads it, field,
# sentinel). Every sentinel differs from every default the settings ConfigMap
# renders (among them 0, 1, 2, 8, 10, 15, 20, 30, 75, 80, 100, 500, 600, 1024,
# 1800, 8000, 10000, 30000, 50051, 1000000 and 1209600000) and from every other
# sentinel, so neither a hardcoded literal nor a cross-wired values key can pass
# by coincidence. The two float sentinels carry a fraction, so a row that
# truncated to an integer could not render them.
CONFIGMAP_KNOBS = [
    pytest.param(
        "OMNI_EVENTS_CONSUMER_LIVENESS_POLL_SECONDS",
        "rabbitmq.consumer_liveness_poll_seconds",
        Settings,
        "consumer_liveness_poll_seconds",
        "47.5",
        id="consumer_liveness_poll_seconds",
    ),
    pytest.param(
        "OMNI_EVENTS_SERVER_ACK_DELAY_SECONDS",
        "rabbitmq.server_ack_delay_seconds",
        Settings,
        "server_ack_delay_seconds",
        "3.25",
        id="server_ack_delay_seconds",
    ),
    pytest.param(
        "OMNI_EVENTS_DEAD_LETTER_QUEUE_MESSAGE_TTL_MS",
        "rabbitmq.dead_letter_queue_message_ttl_ms",
        Settings,
        "dead_letter_queue_message_ttl_ms",
        "86400123",
        id="dead_letter_queue_message_ttl_ms",
    ),
    pytest.param(
        "OMNI_EVENTS_DEAD_LETTER_QUEUE_MAX_LENGTH",
        "rabbitmq.dead_letter_queue_max_length",
        Settings,
        "dead_letter_queue_max_length",
        "54321",
        id="dead_letter_queue_max_length",
    ),
    pytest.param(
        "OMNI_EVENTS_CACHE_WRITER_BUFFER_CAP",
        "redis.cache_writer_buffer_cap",
        Settings,
        "cache_writer_buffer_cap",
        "4321",
        id="cache_writer_buffer_cap",
    ),
    pytest.param(
        "OMNI_EVENTS_UNAUTHORIZED_RECHECK_SECONDS",
        "permissions.storage_permissions.unauthorized_recheck_seconds",
        Settings,
        "unauthorized_recheck_seconds",
        "53",
        id="unauthorized_recheck_seconds",
    ),
    pytest.param(
        "OMNI_EVENTS_PREVIOUSLY_VISIBLE_PATHS_TTL_SECONDS",
        "permissions.storage_permissions.previously_visible_paths_ttl_seconds",
        Settings,
        "previously_visible_paths_ttl_seconds",
        "1234",
        id="previously_visible_paths_ttl_seconds",
    ),
    pytest.param(
        "OMNI_EVENTS_GRPC_KEEPALIVE_TIME_MS",
        "service.grpc.keepaliveTimeMs",
        CommonSettings,
        "grpc_keepalive_time_ms",
        "45001",
        id="grpc_keepalive_time_ms",
    ),
    pytest.param(
        "OMNI_EVENTS_GRPC_KEEPALIVE_TIMEOUT_MS",
        "service.grpc.keepaliveTimeoutMs",
        CommonSettings,
        "grpc_keepalive_timeout_ms",
        "7003",
        id="grpc_keepalive_timeout_ms",
    ),
]

ENV_METRICS_TIMEOUT = "OMNI_EVENTS_SCALER_METRICS_TIMEOUT_SECONDS"
VALUES_METRICS_TIMEOUT = "channelPoolAutoscaling.metricsTimeoutSeconds"
FIELD_METRICS_TIMEOUT = "scaler_metrics_timeout_seconds"
# Differs from the 5.0 default and from every other autoscaler number (2, 3,
# 10, 15, 300, 600, 800, 1800, 8000), with a fraction a truncating row would
# lose.
SENTINEL_METRICS_TIMEOUT = "7.5"

KEEPALIVE_KEYS = ["keepaliveTimeMs", "keepaliveTimeoutMs"]
ENV_KEEPALIVE = {
    "keepaliveTimeMs": "OMNI_EVENTS_GRPC_KEEPALIVE_TIME_MS",
    "keepaliveTimeoutMs": "OMNI_EVENTS_GRPC_KEEPALIVE_TIMEOUT_MS",
}

# gRPC's own server default keepalive time, 2 h in ms: a realistic value of a
# million or more. A values file delivers it as a float64, which Helm prints as
# "7.2e+06" unless the integer helper runs before the guard reads the text.
TWO_HOURS_MS = "7200000"

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


def _render_result(
    *extra_set: tuple[str, str], show_only: str
) -> subprocess.CompletedProcess:
    """Run `helm template` with (flag, key=value) overrides, unchecked.

    The flag is `--set`, `--set-string` or `--set-json`. `--set-json` delivers
    a JSON number as float64, the shape a values file produces, where `--set`
    delivers an int64 for an integer and a string for anything else.
    """
    args = ["helm", "template", "ec", str(CHART_PATH), "--namespace", "storage-api"]
    args.extend(["--show-only", show_only])
    # Before the caller's own overrides: helm takes the last --set, so an
    # explicit policyHook setting in extra_set still wins.
    disable_policy_hook(args)
    for flag, kv in extra_set:
        args.extend([flag, kv])
    return subprocess.run(args, capture_output=True, text=True)


def _render(*extra_set: tuple[str, str], show_only: str) -> str:
    result = _render_result(*extra_set, show_only=show_only)
    assert result.returncode == 0, (
        f"helm template failed:\nstdout:\n{result.stdout}\n" f"stderr:\n{result.stderr}"
    )
    return result.stdout


def _render_error(*extra_set: tuple[str, str], show_only: str) -> str:
    result = _render_result(*extra_set, show_only=show_only)
    assert result.returncode != 0, f"expected the render to fail:\n{result.stdout}"
    return result.stderr


def _only_document(out: str, kind: str) -> dict:
    docs = [d for d in yaml.safe_load_all(out) if d]
    assert len(docs) == 1, f"expected exactly one document, got {len(docs)}:\n{out}"
    assert docs[0]["kind"] == kind, f"unexpected kind:\n{out}"
    return docs[0]


def _settings_data(*extra_set: tuple[str, str]) -> dict[str, str]:
    """The settings ConfigMap's `data`, parsed structurally.

    Parsed rather than scanned: the template's comments mention the values
    keys, and a scan cannot see a value's YAML type.
    """
    out = _render(*extra_set, show_only=SETTINGS_CONFIGMAP_TEMPLATE)
    return _only_document(out, "ConfigMap")["data"]


def _autoscaler_env(*extra_set: tuple[str, str]) -> dict[str, str]:
    """The autoscaler container's env as {name: value}.

    Entries sourced with `valueFrom` carry no `value` and are skipped.
    """
    out = _render(*extra_set, show_only=AUTOSCALER_TEMPLATE)
    container = _only_document(out, "Deployment")["spec"]["template"]["spec"][
        "containers"
    ][0]
    return {e["name"]: e["value"] for e in container["env"] if "value" in e}


def _use_as_environment(monkeypatch, data: dict[str, str]) -> None:
    """Make a rendered env mapping the process environment.

    Every OMNI_EVENTS_* variable the test session set is removed first, so the
    settings read only what the chart rendered.
    """
    for key in [key for key in os.environ if key.startswith("OMNI_EVENTS_")]:
        monkeypatch.delenv(key)
    for key, value in data.items():
        monkeypatch.setenv(key, value)


def _parsed(settings_cls, field: str, text: str):
    """`text` parsed the way pydantic-settings parses the field's env var."""
    return TypeAdapter(settings_cls.model_fields[field].annotation).validate_python(
        text
    )


@pytest.fixture(scope="module")
def default_data() -> dict[str, str]:
    """The settings ConfigMap data of a stock render. Read-only; shared."""
    return _settings_data()


@pytest.fixture(scope="module")
def default_autoscaler_env() -> dict[str, str]:
    """The autoscaler env of a stock render. Read-only; shared."""
    return _autoscaler_env()


@pytest.mark.parametrize(
    "env, values_key, settings_cls, field, sentinel", CONFIGMAP_KNOBS
)
class TestConfigMapKnob:
    """Each new settings ConfigMap row is templated from its own values key."""

    def test_default_render_emits_the_key(
        self, default_data, env, values_key, settings_cls, field, sentinel
    ):
        # Absence IS the bug: no knob, no error, the setting stuck at its code
        # default.
        assert env in default_data

    def test_default_render_is_the_code_default(
        self, default_data, env, values_key, settings_cls, field, sentinel
    ):
        # Parsed as pydantic parses the env var, so an integer default printed
        # in exponent form ("1e+06") fails here rather than at pod startup.
        expected = settings_cls.model_fields[field].default

        assert _parsed(settings_cls, field, default_data[env]) == expected

    def test_follows_its_values_key(
        self, env, values_key, settings_cls, field, sentinel
    ):
        data = _settings_data(("--set", f"{values_key}={sentinel}"))

        assert data[env] == sentinel

    def test_value_renders_as_a_yaml_string(
        self, default_data, env, values_key, settings_cls, field, sentinel
    ):
        # ConfigMap data values must be strings; an unquoted number is rejected
        # by the API server at apply time.
        assert isinstance(default_data[env], str)

    def test_rendered_value_resolves_through_the_reading_settings_class(
        self, monkeypatch, env, values_key, settings_cls, field, sentinel
    ):
        # Built from nothing but the render. A key that does not strip to the
        # field is ignored by pydantic-settings, which leaves the field at its
        # default, never at the sentinel.
        _use_as_environment(
            monkeypatch, _settings_data(("--set", f"{values_key}={sentinel}"))
        )

        assert getattr(settings_cls(), field) == _parsed(settings_cls, field, sentinel)


class TestMetricsTimeoutSeconds:
    """The autoscaler's metrics-scrape timeout is templated into its env.

    The autoscaler pod has no ConfigMap, so its env list is the only way an
    operator reaches the setting.
    """

    def test_default_render_emits_the_key(self, default_autoscaler_env):
        assert ENV_METRICS_TIMEOUT in default_autoscaler_env

    def test_default_render_is_the_code_default(self, default_autoscaler_env):
        expected = ScalerSettings.model_fields[FIELD_METRICS_TIMEOUT].default
        rendered = default_autoscaler_env[ENV_METRICS_TIMEOUT]

        assert _parsed(ScalerSettings, FIELD_METRICS_TIMEOUT, rendered) == expected

    def test_follows_its_values_key(self):
        env = _autoscaler_env(
            ("--set", f"{VALUES_METRICS_TIMEOUT}={SENTINEL_METRICS_TIMEOUT}")
        )

        assert env[ENV_METRICS_TIMEOUT] == SENTINEL_METRICS_TIMEOUT

    def test_value_renders_as_a_yaml_string(self, default_autoscaler_env):
        # Kubernetes requires env[].value to be a string.
        assert isinstance(default_autoscaler_env[ENV_METRICS_TIMEOUT], str)

    def test_rendered_value_resolves_through_scaler_settings(self, monkeypatch):
        env = _autoscaler_env(
            ("--set", f"{VALUES_METRICS_TIMEOUT}={SENTINEL_METRICS_TIMEOUT}")
        )
        _use_as_environment(monkeypatch, env)

        assert ScalerSettings().scaler_metrics_timeout_seconds == float(
            SENTINEL_METRICS_TIMEOUT
        )


def _keepalive_message(key: str, value: str) -> str:
    """The start of the keepalive guard's `fail` text for a refused value."""
    return f"service.grpc.{key} must be an integer >= 1 (got {value})"


@pytest.mark.parametrize("key", KEEPALIVE_KEYS)
class TestKeepaliveGuard:
    """A keepalive value below 1, or not an integer, fails the render.

    Keepalive has no off switch, and the service refuses a value below 1 at
    startup, so 0 -- the natural way to write "disable" -- would otherwise ship
    as a crash-looping pod.
    """

    @pytest.mark.parametrize("value", ["0", "-1"])
    def test_a_non_positive_value_fails_naming_the_key(self, key, value):
        error = _render_error(
            ("--set", f"service.grpc.{key}={value}"),
            show_only=SETTINGS_CONFIGMAP_TEMPLATE,
        )

        assert _keepalive_message(key, value) in error

    def test_a_values_file_zero_fails_naming_the_key(self, key):
        # A values-file 0 is a float64, which the guard must read as 0 too.
        error = _render_error(
            ("--set-json", f"service.grpc.{key}=0"),
            show_only=SETTINGS_CONFIGMAP_TEMPLATE,
        )

        assert _keepalive_message(key, "0") in error

    def test_a_non_integral_value_fails_naming_the_key(self, key):
        # The setting is an int, so 1.5 would otherwise fail only at startup.
        error = _render_error(
            ("--set-json", f"service.grpc.{key}=1.5"),
            show_only=SETTINGS_CONFIGMAP_TEMPLATE,
        )

        assert _keepalive_message(key, "1.5") in error

    def test_the_smallest_valid_value_renders(self, key):
        data = _settings_data(("--set", f"service.grpc.{key}=1"))

        assert data[ENV_KEEPALIVE[key]] == "1"

    def test_a_values_file_million_or_more_renders_as_digits(self, key):
        # The guard reads the text the integer helper produced. Reading the
        # raw float64 instead would see "7.2e+06", which is not plain digits,
        # and refuse gRPC's own default keepalive time.
        data = _settings_data(("--set-json", f"service.grpc.{key}={TWO_HOURS_MS}"))

        assert data[ENV_KEEPALIVE[key]] == TWO_HOURS_MS


# The autoscaler values that must be finite numbers above 0, each guarded at
# render, and the env var each renders to. The autoscaler refuses the same
# values at startup.
AUTOSCALER_TIMING_ENV = {
    VALUES_METRICS_TIMEOUT: ENV_METRICS_TIMEOUT,
    "channelPoolAutoscaling.pollIntervalHotSeconds": (
        "OMNI_EVENTS_SCALER_POLL_INTERVAL_HOT_SECONDS"
    ),
    "channelPoolAutoscaling.pollIntervalColdSeconds": (
        "OMNI_EVENTS_SCALER_POLL_INTERVAL_COLD_SECONDS"
    ),
}

# (flag, value): the `--set` forms reach the template as an int64 ("0", "-1")
# or a string ("0.0", "-0.5"), the `--set-json` forms as a float64, the shape a
# values file produces.
NON_POSITIVE_TIMINGS = [
    pytest.param("--set", "0", id="set-int-zero"),
    pytest.param("--set", "-1", id="set-int-negative"),
    pytest.param("--set", "0.0", id="set-string-zero"),
    pytest.param("--set", "-0.5", id="set-string-negative"),
    pytest.param("--set-json", "0.0", id="values-file-zero"),
    pytest.param("--set-json", "-0.5", id="values-file-negative"),
]


@pytest.mark.parametrize("values_key", list(AUTOSCALER_TIMING_ENV))
class TestAutoscalerTimingGuard:
    """An autoscaler timing value that is not a finite number above 0 fails.

    The autoscaler refuses such a value at startup, so without the guard a
    typo would ship as a crash-looping autoscaler pod.
    """

    @pytest.mark.parametrize("flag, value", NON_POSITIVE_TIMINGS)
    def test_a_non_positive_value_fails_naming_the_key(self, values_key, flag, value):
        error = _render_error(
            (flag, f"{values_key}={value}"), show_only=AUTOSCALER_TEMPLATE
        )

        assert f"{values_key} must be a number > 0" in error

    def test_a_non_numeric_value_fails_naming_the_key(self, values_key):
        error = _render_error(
            ("--set", f"{values_key}=5s"), show_only=AUTOSCALER_TEMPLATE
        )

        assert f"{values_key} must be a number > 0 (got 5s)" in error

    def test_a_non_finite_magnitude_fails_naming_the_key(self, values_key):
        # 1e400 is numeric text that float64 cannot hold; it would reach the
        # autoscaler as infinity.
        error = _render_error(
            ("--set", f"{values_key}=1e400"), show_only=AUTOSCALER_TEMPLATE
        )

        assert f"{values_key} must be a finite number > 0" in error

    def test_a_small_positive_string_renders(self, values_key):
        env = _autoscaler_env(("--set", f"{values_key}=0.001"))

        assert env[AUTOSCALER_TIMING_ENV[values_key]] == "0.001"

    def test_a_small_positive_values_file_float_renders(self, values_key):
        env = _autoscaler_env(("--set-json", f"{values_key}=0.001"))

        assert env[AUTOSCALER_TIMING_ENV[values_key]] == "0.001"

    def test_the_guard_is_skipped_while_autoscaling_is_off(self, values_key):
        # With autoscaling off there is no autoscaler to read the value, so a
        # leftover 0 must not block the service's own render.
        result = _render_result(
            ("--set", "channelPoolAutoscaling.enabled=false"),
            ("--set", f"{values_key}=0"),
            show_only=SETTINGS_CONFIGMAP_TEMPLATE,
        )

        assert result.returncode == 0, result.stderr
