# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import importlib
import os
import warnings
from pathlib import Path

import pytest
from pydantic import ValidationError

from notification_common.config import (
    auth_settings,
    common_settings,
    notification_base_settings,
)
from notification_common.config.common_settings import (
    CommonSettings,
    validate_cors_origins,
)
from notification_common.errors.errors import ServerError
from tests.conftest import refused_fields

FORWARD_HEADERS_ENV = "OMNI_EVENTS_FORWARD_HEADERS"


@pytest.fixture
def rabbitmq_uri_initial_value():
    return "amqp://127.0.0.1:5672"


# Env vars this file's tests mutate or depend on. The shared
# mock_auth_settings fixture sets some of these (e.g.
# OMNI_EVENTS_PERMISSIONS_ENABLED=true) in os.environ at conftest import
# time, so the fixture below clears them in SETUP to give every test a
# clean, fully-defaulted environment regardless of test order, then
# restores the original ambient values on teardown so later test files
# still see the shared auth-on state.
_MANAGED_ENV_VARS = (
    "OMNI_EVENTS_RABBITMQ_URI",
    "OMNI_EVENTS_OPENID_ENABLED",
    "OMNI_EVENTS_PERMISSIONS_ENDPOINT",
    "OMNI_EVENTS_PERMISSIONS_ENABLED",
    "OMNI_EVENTS_RABBITMQ_DURABLE_CHANNEL_POOL_SIZE",
    "OMNI_EVENTS_RABBITMQ_CHANNEL_OVERFLOW_ENABLED",
)


@pytest.fixture(autouse=True)
def reset_settings(rabbitmq_uri_initial_value, mocker):
    """
    Give each test a clean, fully-defaulted settings environment, then
    restore the ambient (shared mock_auth_settings) env state afterward.
    """
    saved_env = {name: os.environ.get(name) for name in _MANAGED_ENV_VARS}

    for name in _MANAGED_ENV_VARS:
        os.environ.pop(name, None)

    importlib.reload(common_settings)
    importlib.reload(auth_settings)

    yield

    mocker.patch("builtins.open", side_effect=FileNotFoundError)

    for name, value in saved_env.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

    CommonSettings.read_secrets()

    importlib.reload(common_settings)
    importlib.reload(auth_settings)


class TestReadSecrets:

    def test_does_nothing_if_secrets_json_file_does_not_exist(
        self, rabbitmq_uri_initial_value
    ):
        importlib.reload(common_settings)
        uri = common_settings.common_settings.rabbitmq_uri
        assert uri == rabbitmq_uri_initial_value

    def test_gets_secrets_out_of_json_file(self, rabbitmq_uri_initial_value, mocker):
        mocker.patch(
            "builtins.open",
            return_value=open(
                Path(__file__).parent.parent / "fixtures/test_secrets.json"
            ),
        )
        importlib.reload(notification_base_settings)
        importlib.reload(common_settings)
        assert common_settings.common_settings.rabbitmq_uri == "some-new-value"


class TestPermissionsEnabled:

    def test_defaults_to_false(self):
        assert CommonSettings().permissions_enabled is False

    def test_env_var_override_enables(self):
        os.environ["OMNI_EVENTS_PERMISSIONS_ENABLED"] = "true"
        importlib.reload(common_settings)
        assert common_settings.common_settings.permissions_enabled is True


class TestStructuredLogging:
    @pytest.fixture(autouse=True)
    def clear_structured_logging_env(self, monkeypatch):
        monkeypatch.delenv("OMNI_EVENTS_STRUCTURED_LOGGING", raising=False)

    def test_defaults_to_false(self):
        assert CommonSettings().structured_logging is False

    def test_env_var_override_enables(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_STRUCTURED_LOGGING", "true")

        assert CommonSettings().structured_logging is True


class TestOtlpLogsEndpoint:
    """The removed OTLP log export setting."""

    def test_leftover_env_var_is_ignored(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_OTLP_LOGS_ENDPOINT", "collector:4317")

        assert not hasattr(CommonSettings(), "otlp_logs_endpoint")


class TestDurableChannelPoolSettings:
    """Behavior-preserving defaults for the durable / DLQ-browse pool."""

    def test_pool_size_defaults_to_100(self):
        assert CommonSettings().rabbitmq_durable_channel_pool_size == 100

    def test_pool_min_size_defaults_to_0(self):
        assert CommonSettings().rabbitmq_durable_channel_pool_min_size == 0

    def test_prefetch_count_defaults_to_500(self):
        assert CommonSettings().rabbitmq_durable_channel_prefetch_count == 500

    def test_wait_ms_defaults_to_500(self):
        assert CommonSettings().rabbitmq_durable_channel_wait_ms == 500

    def test_client_limit_defaults_to_1(self):
        assert CommonSettings().rabbitmq_durable_channel_client_limit == 1

    def test_env_var_override_sets_pool_size(self):
        os.environ["OMNI_EVENTS_RABBITMQ_DURABLE_CHANNEL_POOL_SIZE"] = "250"
        importlib.reload(common_settings)
        settings = common_settings.common_settings
        assert settings.rabbitmq_durable_channel_pool_size == 250


class TestNonDurableChannelPoolSettings:
    """
    Shipped defaults for the pre-existing (now non-durable) channel pool.
    A later release raised the packing defaults: client_limit 1 -> 8 and prefetch
    500 -> 15. The remaining values are unchanged (pool_size 100,
    pool_min_size 75, wait_ms 500, overflow_enabled True); a failure on those
    would be a silent drift, not an expected update.
    """

    def test_pool_size_defaults_to_100(self):
        assert CommonSettings().rabbitmq_channel_pool_size == 100

    def test_pool_min_size_defaults_to_75(self):
        assert CommonSettings().rabbitmq_channel_pool_min_size == 75

    def test_prefetch_count_defaults_to_15(self):
        assert CommonSettings().rabbitmq_channel_prefetch_count == 15

    def test_wait_ms_defaults_to_500(self):
        assert CommonSettings().rabbitmq_channel_wait_ms == 500

    def test_client_limit_defaults_to_8(self):
        assert CommonSettings().rabbitmq_channel_client_limit == 8

    def test_overflow_defaults_to_enabled(self):
        assert CommonSettings().rabbitmq_channel_overflow_enabled is True

    def test_env_var_override_disables_overflow(self):
        os.environ["OMNI_EVENTS_RABBITMQ_CHANNEL_OVERFLOW_ENABLED"] = "false"
        importlib.reload(common_settings)
        settings = common_settings.common_settings
        assert settings.rabbitmq_channel_overflow_enabled is False


class TestDefaultSignalFlagsToTelemetry:
    """metrics_enabled / tracing_enabled fall back to telemetry_enabled."""

    def test_both_default_to_false(self):
        settings = CommonSettings()
        assert settings.metrics_enabled is False
        assert settings.tracing_enabled is False

    def test_unset_signals_inherit_legacy_telemetry_enabled(self):
        settings = CommonSettings(telemetry_enabled=True)
        assert settings.metrics_enabled is True
        assert settings.tracing_enabled is True

    def test_explicit_signal_overrides_legacy(self):
        settings = CommonSettings(telemetry_enabled=True, metrics_enabled=False)
        assert settings.metrics_enabled is False
        assert settings.tracing_enabled is True

    def test_signal_can_enable_without_legacy(self):
        settings = CommonSettings(tracing_enabled=True)
        assert settings.tracing_enabled is True
        assert settings.metrics_enabled is False

    def test_legacy_flag_alone_emits_no_warning(self):
        with warnings.catch_warnings():
            warnings.simplefilter("error")

            settings = CommonSettings(telemetry_enabled=True)

        assert (settings.metrics_enabled, settings.tracing_enabled) == (True, True)


class TestTraceSamplingRatio:
    """OMNI_EVENTS_TRACE_SAMPLING_RATIO: 0 to 1, with blank meaning unset."""

    ENV = "OMNI_EVENTS_TRACE_SAMPLING_RATIO"

    @pytest.fixture(autouse=True)
    def clear_env(self, monkeypatch):
        monkeypatch.delenv(self.ENV, raising=False)

    def test_defaults_to_none(self):
        assert CommonSettings().trace_sampling_ratio is None

    def test_reads_the_env_var(self, monkeypatch):
        monkeypatch.setenv(self.ENV, "0.25")

        assert CommonSettings().trace_sampling_ratio == 0.25

    @pytest.mark.parametrize("value", ["", "  "], ids=["empty", "whitespace"])
    def test_blank_is_unset(self, monkeypatch, value):
        monkeypatch.setenv(self.ENV, value)

        assert CommonSettings().trace_sampling_ratio is None

    @pytest.mark.parametrize("value", ["1.5", "-0.1", "nan"])
    def test_value_outside_zero_to_one_fails_at_load(self, monkeypatch, value):
        monkeypatch.setenv(self.ENV, value)

        with pytest.raises(ValidationError):
            CommonSettings()


KEEPALIVE_FIELDS = ("grpc_keepalive_time_ms", "grpc_keepalive_timeout_ms")
PREFETCH_FIELDS = (
    "rabbitmq_channel_prefetch_count",
    "rabbitmq_durable_channel_prefetch_count",
)


class TestGrpcKeepaliveBounds:
    """
    Both keepalive settings are integers from 1 to 2147483647, checked at load.

    gRPC raises a smaller keepalive time to a 1 ms ping and runs a negative
    timeout as 0, and grpcio cannot pass a value above the C-int ceiling to the
    server; 2147483647 itself means never. Each value is set through the
    environment, as a deployment without a chart sets it.
    """

    @pytest.mark.parametrize("field", KEEPALIVE_FIELDS)
    @pytest.mark.parametrize("value", [1, 2147483647])
    def test_accepts_the_bounds(self, setting_env, field, value):
        setting_env(field, str(value))

        assert getattr(CommonSettings(), field) == value

    @pytest.mark.parametrize("field", KEEPALIVE_FIELDS)
    @pytest.mark.parametrize("value", ["0", "2147483648"])
    def test_refuses_one_past_the_bounds_naming_the_field(
        self, setting_env, field, value
    ):
        setting_env(field, value)

        assert refused_fields(CommonSettings) == [field]


class TestRabbitmqPrefetchCountBounds:
    """
    Both prefetch settings are integers from 0 to 65535, checked at load.

    AMQP basic.qos carries the prefetch count as an unsigned 16-bit field, so a
    value outside that range would fail every channel the pool opens; 0 means
    unlimited and stays accepted. Each value is set through the environment.
    """

    @pytest.mark.parametrize("field", PREFETCH_FIELDS)
    @pytest.mark.parametrize("value", [0, 65535])
    def test_accepts_the_bounds(self, setting_env, field, value):
        setting_env(field, str(value))

        assert getattr(CommonSettings(), field) == value

    @pytest.mark.parametrize("field", PREFETCH_FIELDS)
    @pytest.mark.parametrize("value", ["-1", "65536"])
    def test_refuses_one_past_the_bounds_naming_the_field(
        self, setting_env, field, value
    ):
        setting_env(field, value)

        assert refused_fields(CommonSettings) == [field]


class TestShutdownTimingBounds:
    """
    The shutdown settle delay, drain window and drain poll interval are finite.

    The settle delay and the drain window may be 0, which turns each off; the
    poll interval must be above 0, as a non-positive one busy-loops the drain.
    An infinite delay or window never ends, so the pod waits for the kubelet's
    SIGKILL, and an infinite poll interval reads the stream count only once, at
    the end of the window. Each value is set through the environment.
    """

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("shutdown_settle_delay_seconds", 0.0),
            ("shutdown_drain_window_seconds", 0.0),
            ("shutdown_drain_poll_interval_seconds", 0.001),
        ],
    )
    def test_accepts_the_lowest_value(self, setting_env, field, value):
        setting_env(field, str(value))

        assert getattr(CommonSettings(), field) == value

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("shutdown_settle_delay_seconds", "-0.001"),
            ("shutdown_settle_delay_seconds", "inf"),
            ("shutdown_drain_window_seconds", "-0.001"),
            ("shutdown_drain_window_seconds", "inf"),
            ("shutdown_drain_poll_interval_seconds", "0"),
            ("shutdown_drain_poll_interval_seconds", "inf"),
        ],
    )
    def test_refuses_a_value_out_of_range_naming_the_field(
        self, setting_env, field, value
    ):
        setting_env(field, value)

        assert refused_fields(CommonSettings) == [field]


class TestServiceName:
    """OMNI_EVENTS_SERVICE_NAME: stripped, with blank meaning unset."""

    ENV = "OMNI_EVENTS_SERVICE_NAME"

    @pytest.fixture(autouse=True)
    def clear_env(self, monkeypatch):
        monkeypatch.delenv(self.ENV, raising=False)

    def test_defaults_to_none(self):
        assert CommonSettings().service_name is None

    @pytest.mark.parametrize("value", ["svc", "  svc  "], ids=["bare", "padded"])
    def test_reads_the_stripped_env_var(self, monkeypatch, value):
        monkeypatch.setenv(self.ENV, value)

        assert CommonSettings().service_name == "svc"

    @pytest.mark.parametrize("value", ["", "   "], ids=["empty", "whitespace"])
    def test_blank_is_unset(self, monkeypatch, value):
        monkeypatch.setenv(self.ENV, value)

        assert CommonSettings().service_name is None


class TestAccessLogEnabled:
    """OMNI_EVENTS_ACCESS_LOG_ENABLED: off unless turned on."""

    ENV = "OMNI_EVENTS_ACCESS_LOG_ENABLED"

    @pytest.fixture(autouse=True)
    def clear_env(self, monkeypatch):
        monkeypatch.delenv(self.ENV, raising=False)

    def test_defaults_to_false(self):
        assert CommonSettings().access_log_enabled is False

    def test_reads_the_env_var(self, monkeypatch):
        monkeypatch.setenv(self.ENV, "true")

        assert CommonSettings().access_log_enabled is True


class TestParseAccessLogHeaders:
    """OMNI_EVENTS_ACCESS_LOG_HEADERS: a JSON object of field to header names."""

    ENV = "OMNI_EVENTS_ACCESS_LOG_HEADERS"

    @pytest.fixture(autouse=True)
    def clear_env(self, monkeypatch):
        monkeypatch.delenv(self.ENV, raising=False)

    def test_defaults_to_empty(self):
        assert CommonSettings().access_log_headers == {}

    def test_parses_a_json_object(self, monkeypatch):
        monkeypatch.setenv(self.ENV, '{"ip": "x-forwarded-for", "ua": "user-agent"}')

        assert CommonSettings().access_log_headers == {
            "ip": "x-forwarded-for",
            "ua": "user-agent",
        }

    @pytest.mark.parametrize("value", ["", "  \t"], ids=["empty", "whitespace"])
    def test_blank_is_empty(self, monkeypatch, value):
        monkeypatch.setenv(self.ENV, value)

        assert CommonSettings().access_log_headers == {}

    @pytest.mark.parametrize(
        "value",
        ["{not json", '["x-request-id"]', '{"ip": 1}', '{"ip": null}'],
        ids=["invalid-json", "array", "number-value", "null-value"],
    )
    def test_anything_but_an_object_of_strings_fails_at_load(self, monkeypatch, value):
        monkeypatch.setenv(self.ENV, value)

        with pytest.raises(ValidationError):
            CommonSettings()

    def test_invalid_json_names_the_env_var(self, monkeypatch):
        monkeypatch.setenv(self.ENV, "{not json")

        with pytest.raises(ValidationError, match=self.ENV):
            CommonSettings()

    def test_mapping_given_directly_is_kept(self):
        assert CommonSettings(
            access_log_headers={"rid": "x-request-id"}
        ).access_log_headers == {"rid": "x-request-id"}


#: Each operation-filter field, by the env var that sets it.
OPERATION_FILTER_ENVS = {
    "access_log_include_operations": "OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS",
    "access_log_exclude_operations": "OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS",
}


@pytest.fixture
def operations_env(monkeypatch):
    """
    Clear both operation-filter env vars; return a setter for one of them.

    The setter takes the field name, so a test parametrized over the two fields
    sets the env var that the field is documented to read.
    """
    for env in OPERATION_FILTER_ENVS.values():
        monkeypatch.delenv(env, raising=False)

    def _set(field, value):
        monkeypatch.setenv(OPERATION_FILTER_ENVS[field], value)

    return _set


@pytest.mark.parametrize("field", list(OPERATION_FILTER_ENVS))
class TestSplitOperations:
    """The two operation-filter lists: comma-separated, never JSON."""

    def test_defaults_to_empty(self, operations_env, field):
        assert getattr(CommonSettings(), field) == []

    def test_reads_its_own_env_var(self, operations_env, field):
        operations_env(field, "publish_event")

        assert getattr(CommonSettings(), field) == ["publish_event"]

    def test_splits_on_commas(self, operations_env, field):
        operations_env(field, "publish_event,batch_publish")

        assert getattr(CommonSettings(), field) == ["publish_event", "batch_publish"]

    def test_json_looking_value_is_split_not_parsed(self, operations_env, field):
        operations_env(field, '["a","b"]')

        assert getattr(CommonSettings(), field) == ['["a"', '"b"]']

    def test_accepts_a_list_given_directly(self, operations_env, field):
        assert getattr(CommonSettings(**{field: ["a", " b "]}), field) == ["a", "b"]


@pytest.mark.parametrize("field", list(OPERATION_FILTER_ENVS))
class TestNormalizeOperations:
    @pytest.mark.parametrize(
        "value", ["", " , ,", "   "], ids=["empty", "commas", "whitespace"]
    )
    def test_blank_is_empty(self, operations_env, field, value):
        operations_env(field, value)

        assert getattr(CommonSettings(), field) == []

    def test_strips_drops_blanks_and_duplicates_in_order(self, operations_env, field):
        operations_env(field, " a, b,,c ,a")

        assert getattr(CommonSettings(), field) == ["a", "b", "c"]

    def test_keeps_the_case(self, operations_env, field):
        operations_env(field, "Publish_event,publish_event")

        assert getattr(CommonSettings(), field) == ["Publish_event", "publish_event"]


class TestOperationFilterSettings:
    def test_both_lists_set_load_without_error(self, operations_env):
        # Refusing both is check_operation_filter's job, at startup, and only
        # while access logs are on; the autoscaler loads these settings too.
        for field in OPERATION_FILTER_ENVS:
            operations_env(field, "publish_event")

        settings = CommonSettings()

        assert (
            settings.access_log_include_operations,
            settings.access_log_exclude_operations,
        ) == (["publish_event"], ["publish_event"])


@pytest.fixture
def forward_headers_env(monkeypatch):
    """Return a callable that sets OMNI_EVENTS_FORWARD_HEADERS, cleared first."""
    monkeypatch.delenv(FORWARD_HEADERS_ENV, raising=False)

    def _set(value):
        monkeypatch.setenv(FORWARD_HEADERS_ENV, value)

    return _set


class TestParseForwardHeaders:
    """OMNI_EVENTS_FORWARD_HEADERS: a comma-separated list, never JSON."""

    def test_defaults_to_empty(self, forward_headers_env):
        assert CommonSettings().forward_headers == []

    def test_reads_a_plain_value_without_parsing_json(self, forward_headers_env):
        forward_headers_env("x-request-id")

        assert CommonSettings().forward_headers == ["x-request-id"]

    def test_splits_on_commas(self, forward_headers_env):
        forward_headers_env("x-request-id,x-forwarded-for")

        assert CommonSettings().forward_headers == ["x-request-id", "x-forwarded-for"]

    def test_accepts_a_list_given_directly(self):
        assert CommonSettings(forward_headers=["x-request-id"]).forward_headers == [
            "x-request-id"
        ]


class TestValidateForwardHeaders:
    @pytest.mark.parametrize(
        "value", ["", " , ,", "  "], ids=["empty", "commas", "whitespace"]
    )
    def test_blank_is_empty(self, forward_headers_env, value):
        forward_headers_env(value)

        assert CommonSettings().forward_headers == []

    def test_strips_lower_cases_and_drops_blanks_and_duplicates(
        self, forward_headers_env
    ):
        forward_headers_env(" X-Request-Id , ,User-Agent,x-request-id,X-REQUEST-ID ")

        assert CommonSettings().forward_headers == ["x-request-id", "user-agent"]

    def test_keeps_a_never_forwarded_name(self, forward_headers_env):
        # The never-forwarded names are dropped, with a warning, when the list
        # is first used, not while the settings load.
        forward_headers_env("Authorization")

        assert CommonSettings().forward_headers == ["authorization"]

    @pytest.mark.parametrize(
        "entry",
        ["x request id", '["x-request-id"]', '"x-request-id"', "x-request-id:"],
        ids=["space", "json-array", "quoted", "colon"],
    )
    def test_refuses_an_entry_that_is_not_a_header_name(
        self, forward_headers_env, entry
    ):
        forward_headers_env(f"x-forwarded-for,{entry}")

        with pytest.raises(ValidationError):
            CommonSettings()

    def test_refusal_names_the_env_var_and_the_entry(self, forward_headers_env):
        forward_headers_env("x-forwarded-for,x request id")

        with pytest.raises(ValidationError) as error:
            CommonSettings()

        assert (
            FORWARD_HEADERS_ENV in str(error.value),
            "'x request id'" in str(error.value),
        ) == (True, True)


class TestParseCorsAllowOrigins:
    """Parsing OMNI_EVENTS_CORS_ALLOW_ORIGINS into the origin allow-list."""

    @pytest.fixture(autouse=True)
    def restore_cors_env(self, monkeypatch):
        monkeypatch.delenv("OMNI_EVENTS_CORS_ALLOW_ORIGINS", raising=False)

    def test_defaults_to_empty(self):
        assert CommonSettings().cors_allow_origins == []

    def test_parses_comma_separated_env(self, monkeypatch):
        monkeypatch.setenv(
            "OMNI_EVENTS_CORS_ALLOW_ORIGINS",
            " https://a.example.com , https://b.example.com,",
        )
        assert CommonSettings().cors_allow_origins == [
            "https://a.example.com",
            "https://b.example.com",
        ]

    def test_parses_json_array_env(self, monkeypatch):
        monkeypatch.setenv(
            "OMNI_EVENTS_CORS_ALLOW_ORIGINS", '[" https://a.example.com"]'
        )
        assert CommonSettings().cors_allow_origins == ["https://a.example.com"]

    def test_empty_env_is_empty(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_CORS_ALLOW_ORIGINS", "")
        assert CommonSettings().cors_allow_origins == []


class TestValidateCorsAllowOrigins:
    """The field validator applies validate_cors_origins when settings load."""

    def test_refused_origin_in_env_fails_at_load(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_CORS_ALLOW_ORIGINS", "null")
        with pytest.raises(ServerError, match="must not contain 'null'"):
            CommonSettings()


class TestValidateCorsOrigins:
    """Normalizing and refusing entries of the CORS origin allow-list."""

    def test_trims_and_lower_cases(self):
        assert validate_cors_origins([" HTTPS://App.Example.com:8443 "]) == [
            "https://app.example.com:8443"
        ]

    def test_drops_blank_entries(self):
        assert validate_cors_origins(["", "  ", "https://a.example.com"]) == [
            "https://a.example.com"
        ]

    @pytest.mark.parametrize("origin", ["*", "null", " NULL "])
    def test_refuses_origins_unsafe_with_credentials(self, origin):
        with pytest.raises(ServerError, match="must not contain"):
            validate_cors_origins([origin])

    @pytest.mark.parametrize(
        "origin",
        [
            "https://app.example.com/",
            "https://app.example.com/path",
            "app.example.com",
            "ftp://app.example.com",
            "https://app.example.com?x=1",
            "https://*.example.com",
            "https://user:pw@app.example.com",
            "https://app.example.com:",
            "https://app.example.com:abc",
            "https://ex\u00e4mple.com",
            "http://app.example.com.",
            "https://app.example.com:443",
            "http://app.example.com:80",
            "https://app.example.com:080",
            "https://app.example.com:0",
            "https://app.example.com:99999",
            "https://[::ffff:127.0.0.1]",
            "https://[2001:0db8::1]",
            "https://[:]",
            "https://999.999.999.999",
            "https://1.2.3",
            "https://[1:0:0:2::3:4]",
            "https://[1::1:1:1:1:1:1]",
            "https://0x7f.0.0.1",
            "https://example.123",
        ],
    )
    def test_refuses_entries_that_are_not_origins(self, origin):
        with pytest.raises(ServerError, match="is not written the way browsers send"):
            validate_cors_origins([origin])

    @pytest.mark.parametrize(
        "origin",
        [
            "http://localhost:3000",
            "https://[::1]:8443",
            "https://xn--exmple-cua.com",
            "https://a_b.example.com",
            "http://127.0.0.1:8080",
            "https://[::ffff:7f00:1]",
            "https://[2001:db8::1]:8443",
            "https://[2001:db8:0:1::1]",
            "https://[1::2:0:0:3:4]",
            "https://[1:0:1:1:1:1:1:1]",
            "https://-foo.example.com",
            "http://app.example.com:443",
        ],
    )
    def test_accepts_bare_origins(self, origin):
        assert validate_cors_origins([origin]) == [origin]

    def test_refuses_a_single_string(self):
        with pytest.raises(ServerError, match="not a single string"):
            validate_cors_origins("https://a.example.com")
