# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The checks the settings run at load and at startup, and the lookups that read
the live settings.
"""

import importlib
import json

import pytest
from notification_common.errors.errors import ServerError

from app.config import settings
from app.config.event_permission import EventPermission


class TestRedisEnabled:
    def test_defaults_to_false(self):
        assert settings.settings.redis_enabled is False

    def test_sets_redis_enabled_from_env(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_REDIS_ENABLED", "True")
        monkeypatch.setenv("OMNI_EVENTS_REDIS_URI", "test-uri")
        importlib.reload(settings)

        assert settings.settings.redis_enabled is True


class TestValidatePermissionsSettings:
    """
    Covers the permission-service gate of the two-gate
    validate_auth_settings contract. The gate is now independent:
    permissions_enabled=true requires permissions_endpoint specifically
    (storage endpoints no longer satisfy it), and a disabled gate leaves
    its endpoint inert. The removed OR-semantics ("permissions_enabled is
    true but neither ... nor storage_permissions_endpoints") is gone.

    Tests that need no YAML-provided endpoints must clear the YAML
    file path, because YAML has higher priority than env vars in the
    settings source order.
    """

    def test_raises_when_permissions_enabled_but_no_endpoint(self, monkeypatch):
        # Storage endpoints (YAML) no longer satisfy this gate, so clearing
        # only permissions_endpoint (and the YAML path) must still raise.
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_ENABLED", "true")
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_ENDPOINT", "")
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_YAML_FILE_PATH", "")

        with pytest.raises(
            Exception,
            match="permissions_enabled is true but permissions_endpoint",
        ):
            importlib.reload(settings)

    def test_passes_when_permissions_enabled_with_permissions_endpoint(
        self, monkeypatch
    ):
        # One-gate-on/other-off: the permission-service gate is satisfied by
        # permissions_endpoint alone and does NOT require storage endpoints.
        # Clear the YAML path so no storage endpoints leak in.
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_ENABLED", "true")
        monkeypatch.setenv(
            "OMNI_EVENTS_PERMISSIONS_ENDPOINT",
            "https://permissions.example.com",
        )
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_YAML_FILE_PATH", "")
        importlib.reload(settings)

        assert settings.settings.permissions_enabled is True
        assert settings.settings.storage_permissions_enabled is False
        assert settings.settings.storage_permissions_endpoints == []

    def test_passes_when_permissions_disabled_with_endpoints_set(self, monkeypatch):
        # A disabled permission-service gate leaves its endpoint inert: no
        # ServerError even with permissions_endpoint (env) and
        # storage_permissions_endpoints (YAML fixture) both populated.
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_ENABLED", "false")
        monkeypatch.setenv(
            "OMNI_EVENTS_PERMISSIONS_ENDPOINT",
            "https://permissions.example.com",
        )
        importlib.reload(settings)

        assert settings.settings.permissions_enabled is False
        assert settings.settings.permissions_endpoint == (
            "https://permissions.example.com"
        )
        assert settings.settings.storage_permissions_endpoints == ["ep_1", "ep_2"]


class TestValidateStoragePermissionsSettings:
    """
    Covers the storage gate of the two-gate validate_auth_settings
    contract, symmetric to the permission-service gate:
    storage_permissions_enabled=true requires storage_permissions_endpoints
    specifically (permissions_endpoint no longer satisfies it), and a
    disabled gate leaves its endpoints inert.

    storage_permissions_endpoints is sourced from the YAML fixture
    (test_event_permissions.yml), so tests that need zero storage
    endpoints must clear the YAML file path.
    """

    def test_storage_permissions_enabled_defaults_to_false(self):
        assert settings.settings.storage_permissions_enabled is False

    def test_raises_when_storage_enabled_but_no_endpoints(self, monkeypatch):
        # Clear the YAML path (the storage endpoints' source); reset_env_vars
        # already deletes the env override, so the storage gate has zero
        # endpoints to validate. (An empty-string env value would fail JSON
        # parsing for the list[str] field before validation, so delenv it.)
        monkeypatch.setenv("OMNI_EVENTS_STORAGE_PERMISSIONS_ENABLED", "true")
        monkeypatch.delenv("OMNI_EVENTS_STORAGE_PERMISSIONS_ENDPOINTS", raising=False)
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_YAML_FILE_PATH", "")

        with pytest.raises(
            Exception,
            match=(
                "storage_permissions_enabled is true but "
                "storage_permissions_endpoints"
            ),
        ):
            importlib.reload(settings)

    def test_passes_when_storage_enabled_with_storage_endpoints(self, monkeypatch):
        # One-gate-on/other-off: the storage gate is satisfied by the
        # YAML-provided storage endpoints alone and does NOT require
        # permissions_endpoint. Clear permissions_endpoint to prove that.
        monkeypatch.setenv("OMNI_EVENTS_STORAGE_PERMISSIONS_ENABLED", "true")
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_ENDPOINT", "")
        importlib.reload(settings)

        assert settings.settings.storage_permissions_enabled is True
        assert settings.settings.permissions_enabled is False
        assert settings.settings.storage_permissions_endpoints == ["ep_1", "ep_2"]

    def test_passes_when_storage_disabled_with_endpoints_set(self, monkeypatch):
        # A disabled storage gate leaves its endpoints inert: no ServerError
        # even with the YAML-provided storage endpoints populated.
        monkeypatch.setenv("OMNI_EVENTS_STORAGE_PERMISSIONS_ENABLED", "false")
        importlib.reload(settings)

        assert settings.settings.storage_permissions_enabled is False
        assert settings.settings.storage_permissions_endpoints == ["ep_1", "ep_2"]


class TestValidatePerQueuePermissionsSettings:
    """
    Per-queue durable-queue checks are a mode of the permission service's
    checks, so the service refuses to start with them on and that service
    off: every check would pass while the deployment believed its queues
    were isolated.
    """

    def test_defaults_to_false(self):
        assert settings.settings.per_queue_permissions_enabled is False

    def test_raises_when_on_but_permissions_disabled(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_PER_QUEUE_PERMISSIONS_ENABLED", "true")
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_ENABLED", "false")

        with pytest.raises(
            ServerError,
            match="per_queue_permissions_enabled is true but permissions_enabled",
        ):
            importlib.reload(settings)

    def test_loads_when_on_with_permissions_enabled(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_PER_QUEUE_PERMISSIONS_ENABLED", "true")
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_ENABLED", "true")
        monkeypatch.setenv(
            "OMNI_EVENTS_PERMISSIONS_ENDPOINT", "https://permissions.example.com"
        )
        importlib.reload(settings)

        assert settings.settings.per_queue_permissions_enabled is True

    def test_loads_when_off_with_permissions_disabled(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_PER_QUEUE_PERMISSIONS_ENABLED", "false")
        monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_ENABLED", "false")
        importlib.reload(settings)

        assert settings.settings.per_queue_permissions_enabled is False


def test_default_deploy_posture_loads_without_crash_loop(monkeypatch):
    # Crash-loop regression guard: the DEFAULT-deploy posture is BOTH gates
    # off (permissions_enabled and storage_permissions_enabled unset/false)
    # with principal_source at its default and no endpoints configured.
    # Clearing the YAML path and the env overrides that reset_env_vars seeds
    # reproduces that posture; settings must reload cleanly with no startup
    # ServerError and no endpoints required.
    monkeypatch.delenv("OMNI_EVENTS_PERMISSIONS_ENABLED", raising=False)
    monkeypatch.delenv("OMNI_EVENTS_STORAGE_PERMISSIONS_ENABLED", raising=False)
    monkeypatch.delenv("OMNI_EVENTS_PRINCIPAL_SOURCE", raising=False)
    monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_ENDPOINT", "")
    monkeypatch.delenv("OMNI_EVENTS_STORAGE_PERMISSIONS_ENDPOINTS", raising=False)
    monkeypatch.setenv("OMNI_EVENTS_PERMISSIONS_YAML_FILE_PATH", "")

    importlib.reload(settings)

    assert settings.settings.permissions_enabled is False
    assert settings.settings.storage_permissions_enabled is False
    assert settings.settings.storage_permissions_endpoints == []


class TestValidateRedisSettings:
    def test_raises_error_when_redis_enabled_but_uri_empty(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_REDIS_ENABLED", "True")
        monkeypatch.setenv("OMNI_EVENTS_REDIS_URI", "")

        with pytest.raises(Exception, match="redis_uri must be provided"):
            importlib.reload(settings)

    def test_does_not_raise_when_redis_enabled_and_uri_provided(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_REDIS_ENABLED", "True")
        monkeypatch.setenv("OMNI_EVENTS_REDIS_URI", "test-uri")
        importlib.reload(settings)

        assert settings.settings.redis_enabled is True

    def test_does_not_raise_when_redis_disabled_and_uri_empty(self, monkeypatch):
        monkeypatch.setenv("OMNI_EVENTS_REDIS_ENABLED", "False")
        monkeypatch.setenv("OMNI_EVENTS_REDIS_URI", "")
        importlib.reload(settings)

        assert settings.settings.redis_enabled is False


#: The RabbitMQ management API variables, set to a complete, valid
#: configuration with the switch on. Tests override or unset one at a time.
MANAGEMENT_ENABLED_ENV = "OMNI_EVENTS_RABBITMQ_MANAGEMENT_ENABLED"
MANAGEMENT_URL_ENV = "OMNI_EVENTS_RABBITMQ_MANAGEMENT_URL"
MANAGEMENT_USERNAME_ENV = "OMNI_EVENTS_RABBITMQ_MANAGEMENT_USERNAME"
MANAGEMENT_PASSWORD_ENV = "OMNI_EVENTS_RABBITMQ_MANAGEMENT_PASSWORD"
MANAGEMENT_PASSWORD = "reader-s3cret-password"
MANAGEMENT_ENV = {
    MANAGEMENT_ENABLED_ENV: "true",
    MANAGEMENT_URL_ENV: "http://rabbitmq.example.com:15672",
    MANAGEMENT_USERNAME_ENV: "bindings-reader",
    MANAGEMENT_PASSWORD_ENV: MANAGEMENT_PASSWORD,
}

# Each URL the check refuses. Every one carries the marker "leaky" somewhere,
# so a message that echoed the value would carry it too.
REJECTED_MANAGEMENT_URLS = [
    pytest.param("ftp://leaky-host:15672", id="bad-scheme"),
    pytest.param("leaky-host:15672", id="no-scheme"),
    pytest.param("http://:15672/leaky-path", id="no-host"),
    pytest.param("http://leaky-user:leaky-pass@host:15672", id="credentials"),
    pytest.param("http://leaky-user@host:15672", id="username-only"),
    pytest.param("http://[leaky-host", id="unparseable"),
    pytest.param("http://leaky-host:port", id="non-numeric-port"),
    pytest.param("http://leaky-host:99999", id="out-of-range-port"),
    pytest.param("http://leaky-host:15672?x=1", id="query"),
    pytest.param("http://leaky-host:15672#f", id="fragment"),
    pytest.param("http://leaky-host:15672?", id="bare-question-mark"),
    pytest.param("http://leaky-host:15672#", id="bare-hash"),
]


@pytest.fixture
def management_env(monkeypatch):
    """
    Reload the settings with the complete management configuration (switch
    on) plus the given overrides; an override of ``None`` unsets that
    variable.
    """

    def _apply(overrides=None):
        for name, value in {**MANAGEMENT_ENV, **(overrides or {})}.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        importlib.reload(settings)
        return settings.settings

    return _apply


class TestRabbitmqManagementEnabled:
    """The management API switch is off by default and read from its variable."""

    def test_defaults_to_false(self, management_env):
        live_settings = management_env({MANAGEMENT_ENABLED_ENV: None})

        assert live_settings.rabbitmq_management_enabled is False

    @pytest.mark.parametrize(
        "value, expected",
        [
            pytest.param("true", True, id="true"),
            pytest.param("false", False, id="false"),
            pytest.param("True", True, id="capitalized-true"),
            pytest.param("0", False, id="zero"),
        ],
    )
    def test_reads_the_variable(self, management_env, value, expected):
        live_settings = management_env({MANAGEMENT_ENABLED_ENV: value})

        assert live_settings.rabbitmq_management_enabled is expected


class TestRequireRabbitmqManagementSettingsWithTheSwitchOff:
    """
    With the management API switch off, the product default, the startup
    check accepts whatever the management variables hold: nothing reads them.
    """

    def test_accepts_no_management_variable(self, management_env):
        live_settings = management_env(
            {
                MANAGEMENT_ENABLED_ENV: None,
                MANAGEMENT_URL_ENV: None,
                MANAGEMENT_USERNAME_ENV: None,
                MANAGEMENT_PASSWORD_ENV: None,
            }
        )

        assert live_settings.require_rabbitmq_management_settings() is None

    def test_accepts_an_explicit_false_with_no_management_variable(
        self, management_env
    ):
        live_settings = management_env(
            {
                MANAGEMENT_ENABLED_ENV: "false",
                MANAGEMENT_URL_ENV: None,
                MANAGEMENT_USERNAME_ENV: None,
                MANAGEMENT_PASSWORD_ENV: None,
            }
        )

        assert live_settings.require_rabbitmq_management_settings() is None

    @pytest.mark.parametrize("url", REJECTED_MANAGEMENT_URLS)
    def test_accepts_a_url_it_would_refuse_with_the_switch_on(
        self, management_env, url
    ):
        # The values are inert while the switch is off, so their presence or
        # shape decides nothing.
        live_settings = management_env(
            {MANAGEMENT_ENABLED_ENV: "false", MANAGEMENT_URL_ENV: url}
        )

        assert live_settings.require_rabbitmq_management_settings() is None


class TestRequireRabbitmqManagementSettings:
    """
    With the management API switch on, the service refuses to start without
    a usable management API endpoint and credential (``app.main.run`` calls
    this check), while importing the settings needs none of them.
    """

    @staticmethod
    def _refusal(live_settings) -> str:
        with pytest.raises(ServerError) as raised:
            live_settings.require_rabbitmq_management_settings()
        return str(raised.value)

    def test_settings_load_without_any_management_variable(self, management_env):
        # The OpenAPI generator, the publish checks and the image's import
        # smoke test all import the settings with no broker configured.
        live_settings = management_env(
            {
                MANAGEMENT_URL_ENV: None,
                MANAGEMENT_USERNAME_ENV: None,
                MANAGEMENT_PASSWORD_ENV: None,
            }
        )

        assert live_settings.rabbitmq_management_url == ""

    def test_accepts_a_complete_configuration(self, management_env):
        live_settings = management_env()

        assert live_settings.require_rabbitmq_management_settings() is None

    @pytest.mark.parametrize(
        "missing",
        [MANAGEMENT_URL_ENV, MANAGEMENT_USERNAME_ENV, MANAGEMENT_PASSWORD_ENV],
    )
    def test_names_a_missing_variable(self, management_env, missing):
        live_settings = management_env({missing: None})

        assert f"{missing} is not set" in self._refusal(live_settings)

    @pytest.mark.parametrize(
        "missing",
        [MANAGEMENT_URL_ENV, MANAGEMENT_USERNAME_ENV, MANAGEMENT_PASSWORD_ENV],
    )
    def test_a_blank_value_counts_as_missing(self, management_env, missing):
        live_settings = management_env({missing: "   "})

        assert f"{missing} is not set" in self._refusal(live_settings)

    def test_names_every_missing_variable_at_once(self, management_env):
        live_settings = management_env(
            {
                MANAGEMENT_URL_ENV: None,
                MANAGEMENT_USERNAME_ENV: None,
                MANAGEMENT_PASSWORD_ENV: None,
            }
        )

        assert (
            f"{MANAGEMENT_URL_ENV}, {MANAGEMENT_USERNAME_ENV}, "
            f"{MANAGEMENT_PASSWORD_ENV} are not set"
        ) in self._refusal(live_settings)

    def test_does_not_name_a_variable_that_is_set(self, management_env):
        live_settings = management_env({MANAGEMENT_USERNAME_ENV: None})

        message = self._refusal(live_settings)

        assert MANAGEMENT_URL_ENV not in message

    def test_a_missing_variable_message_never_carries_the_password(
        self, management_env
    ):
        live_settings = management_env({MANAGEMENT_URL_ENV: None})

        assert MANAGEMENT_PASSWORD not in self._refusal(live_settings)

    @pytest.mark.parametrize("url", REJECTED_MANAGEMENT_URLS)
    def test_rejects_a_url_naming_the_variable(self, management_env, url):
        live_settings = management_env({MANAGEMENT_URL_ENV: url})

        assert MANAGEMENT_URL_ENV in self._refusal(live_settings)

    @pytest.mark.parametrize("url", REJECTED_MANAGEMENT_URLS)
    def test_a_rejected_url_is_never_echoed(self, management_env, url):
        # An operator may have written credentials into the URL.
        live_settings = management_env({MANAGEMENT_URL_ENV: url})

        assert "leaky" not in self._refusal(live_settings)

    @pytest.mark.parametrize("url", REJECTED_MANAGEMENT_URLS)
    def test_a_rejected_url_message_never_carries_the_password(
        self, management_env, url
    ):
        live_settings = management_env({MANAGEMENT_URL_ENV: url})

        assert MANAGEMENT_PASSWORD not in self._refusal(live_settings)

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param("http://rabbitmq.example.com:15672", id="http-with-port"),
            pytest.param("https://broker.example.com", id="https-default-port"),
            pytest.param("http://10.0.0.5:15672", id="ip-address"),
            pytest.param("https://broker.example.com/rabbitmq", id="base-path"),
            pytest.param("https://broker.example.com/rabbitmq/", id="trailing-slash"),
        ],
    )
    def test_accepts_a_base_url(self, management_env, url):
        live_settings = management_env({MANAGEMENT_URL_ENV: url})

        assert live_settings.require_rabbitmq_management_settings() is None

    def test_the_password_stays_out_of_the_settings_repr(self, management_env):
        live_settings = management_env()

        assert MANAGEMENT_PASSWORD not in repr(live_settings)


class TestEventPermissionsConfig:
    """
    The lookup reads the live settings instance on every call, so a change to
    the configured permissions is seen by the next lookup.
    """

    FIRST = EventPermission(event_type="first-event", action="read-first")
    SECOND = EventPermission(event_type="second-event", action="read-second")

    def test_returns_the_matching_permission(self, mocker):
        mocker.patch.object(
            settings.settings, "event_permissions", [self.FIRST, self.SECOND]
        )

        assert settings.event_permissions_config("second-event") == self.SECOND

    def test_returns_none_for_an_unconfigured_event_type(self, mocker):
        mocker.patch.object(settings.settings, "event_permissions", [self.FIRST])

        assert settings.event_permissions_config("other-event") is None

    def test_matches_the_event_type_exactly(self, mocker):
        # A spelling variant is mapped to the entry's own spelling by the
        # caller (permissions.authorization_event_type), not here.
        mocker.patch.object(settings.settings, "event_permissions", [self.FIRST])

        assert settings.event_permissions_config("FIRST-EVENT") is None

    def test_sees_a_permission_configured_after_an_earlier_lookup(self, mocker):
        mocker.patch.object(settings.settings, "event_permissions", [])
        settings.event_permissions_config("first-event")
        mocker.patch.object(settings.settings, "event_permissions", [self.FIRST])

        assert settings.event_permissions_config("first-event") == self.FIRST


class TestStorageEndpoint:
    """
    The endpoint is read from the live settings instance on every call, so a
    change to the configured endpoints is seen by the next call.
    """

    def test_adds_a_missing_trailing_slash(self, mocker):
        endpoints = ["https://storage.example.com"]
        mocker.patch.object(
            settings.settings, "storage_permissions_endpoints", endpoints
        )

        assert settings.storage_endpoint() == "https://storage.example.com/"

    def test_keeps_an_existing_trailing_slash(self, mocker):
        endpoints = ["https://storage.example.com/"]
        mocker.patch.object(
            settings.settings, "storage_permissions_endpoints", endpoints
        )

        assert settings.storage_endpoint() == "https://storage.example.com/"

    def test_sees_an_endpoint_configured_after_an_earlier_call(self, mocker):
        first = ["https://first.example.com/"]
        mocker.patch.object(settings.settings, "storage_permissions_endpoints", first)
        settings.storage_endpoint()
        second = ["https://second.example.com/"]
        mocker.patch.object(settings.settings, "storage_permissions_endpoints", second)

        assert settings.storage_endpoint() == "https://second.example.com/"


class TestValidateAccessLogHeaders:
    """
    An access-log header map that copies Last-Event-ID, which carries the
    non-durable stream's reconnect token, is refused at load; the message
    names the env var and the record field, never another entry's header.
    """

    @staticmethod
    def _load(monkeypatch, headers: dict):
        monkeypatch.setenv("OMNI_EVENTS_ACCESS_LOG_HEADERS", json.dumps(headers))
        return settings.Settings()

    @pytest.mark.parametrize(
        "header", ["Last-Event-ID", "last-event-id", "LAST-EVENT-ID"]
    )
    def test_last_event_id_is_refused_in_any_case(self, monkeypatch, header):
        with pytest.raises(ServerError, match="Last-Event-ID"):
            self._load(monkeypatch, {"resume": header})

    def test_the_refusal_names_the_env_var_and_the_field(self, monkeypatch):
        with pytest.raises(ServerError) as exc_info:
            self._load(monkeypatch, {"resume": "last-event-id"})

        assert "OMNI_EVENTS_ACCESS_LOG_HEADERS maps the record field 'resume'" in str(
            exc_info.value
        )

    def test_the_refusal_names_no_other_entry(self, monkeypatch):
        with pytest.raises(ServerError) as exc_info:
            self._load(
                monkeypatch, {"ua": "x-sentinel-header", "resume": "last-event-id"}
            )

        assert "x-sentinel-header" not in str(exc_info.value)

    def test_other_headers_load(self, monkeypatch):
        loaded = self._load(monkeypatch, {"ua": "user-agent"})

        assert loaded.access_log_headers == {"ua": "user-agent"}
