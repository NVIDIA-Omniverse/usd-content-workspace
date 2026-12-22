# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import re
from typing import NamedTuple

import pytest
from notification_common.config.auth_settings import AuthSettings
from notification_common.config.common_settings import CommonSettings

from app.config.settings import Settings
from tests.helm.conftest import (
    ALL_SIGNALS_ON,
    ALL_SIGNALS_ON_EXCLUDE,
    ENV_PREFIX,
    HTTP_HEALTH_PROBES,
    LEGACY_TELEMETRY_ON,
    METRICS_ON,
    SETTINGS_CONFIGMAP_TEMPLATE,
    TRACING_ON,
    apply_rendered_data,
    render,
    render_error,
    render_raw,
    requires_helm,
    settings_data,
)

pytestmark = requires_helm

ENV_LOG_LEVEL = "OMNI_EVENTS_LOG_LEVEL"


def _configmap_value(output: str, key: str) -> str:
    needle = f"{key}:"
    for line in output.splitlines():
        if needle in line:
            return line.split(":", 1)[1].strip().strip('"')
    raise AssertionError(f"{key} not found in rendered output")


def _principal_id_claim(output: str) -> str:
    return _configmap_value(output, "OMNI_EVENTS_PRINCIPAL_ID_CLAIM")


class TestRestMaxRequestBytes:
    """The REST body cap renders as a plain byte count, not in float notation.

    Helm decodes a number this large as a float64, so the row pipes it through
    `int64`. Without that it renders as 4.194304e+06, which pydantic-settings
    cannot parse as an integer -- a value the chart ships by default would
    crash-loop the pod. Presence of the key itself is covered by
    test_settings_coverage.py; what is pinned here is the rendered form.
    """

    def test_default_render_emits_the_plain_byte_count(self):
        value = _configmap_value(render(), "OMNI_EVENTS_REST_MAX_REQUEST_BYTES")

        assert value == "4194304"

    def test_follows_its_values_key(self):
        # A sentinel distinct from every other number the ConfigMap renders,
        # so a row cross-wired to another values key cannot pass by accident.
        output = render("rest.maxRequestBytes=7340032")

        assert (
            _configmap_value(output, "OMNI_EVENTS_REST_MAX_REQUEST_BYTES") == "7340032"
        )


# The auth values of the deployment repository's dev environment
# (environments/dev/openid.yaml plus the service's own values file): an OpenID
# provider with the "default" client registration and the oid principal claim,
# the HTTPProxy with the Envoy auth extension, and permissions enforcement, but
# no principalSource.
DEPLOYMENT_AUTH_VALUES = (
    "httpProxy.enabled=true",
    "httpProxy.authExtension.enabled=true",
    "openId.enabled=true",
    "openId.tokenVerificationType=jwt",
    "openId.openIdConfigurationUri=https://idp.example.com/.well-known/openid-configuration",
    "openId.clientRegistrations[0].name=default",
    "openId.clientRegistrations[0].clientId=default-client",
    "openId.principalIdClaim=oid",
    "permissions.enabled=true",
    "permissions.endpoint=http://permission-service:3000",
)

URI_ONLY = ("openId.openIdConfigurationUri=https://idp.example.com/x",)

# The values that let the service verify tokens itself: a discovery URI and a
# "default" client registration, whose clientId is the audience.
OPENID_CONFIGURED = (
    "openId.openIdConfigurationUri=https://idp.example.com/.well-known/openid-configuration",
    "openId.clientRegistrations[0].name=default",
    "openId.clientRegistrations[0].clientId=default-client",
)

JWT = ("principalSource=jwt", *OPENID_CONFIGURED)

AUDIENCE_KIND_MESSAGE = "openId.additionalJwtAudience must be a YAML list"
JWT_AUDIENCE_MESSAGE = "principalSource jwt needs at least one JWT audience"


@pytest.fixture(scope="module")
def deployment_data() -> dict:
    """The settings ConfigMap data rendered from DEPLOYMENT_AUTH_VALUES."""
    return settings_data(*DEPLOYMENT_AUTH_VALUES)


class TestPrincipalIdClaim:
    def test_default_render_emits_non_empty_claim(self):
        # The principalIdClaim-for-jwtUnverified invariant: the DEFAULT chart
        # render (principalSource=jwtUnverified) must carry a non-empty
        # OMNI_EVENTS_PRINCIPAL_ID_CLAIM. If it were dropped, the code default
        # would extract the wrong principal.
        assert _principal_id_claim(render()) != ""

    def test_deployment_values_render_the_configured_claim(self, deployment_data):
        assert deployment_data["OMNI_EVENTS_PRINCIPAL_ID_CLAIM"] == "oid"

    def test_disabled_principal_source_omits_claim(self):
        # principalSource=disabled is the only mode that drops the claim,
        # locking the gating contract both ways.
        assert _principal_id_claim(render("principalSource=disabled")) == ""


class TestPrincipalSource:
    def test_chart_defaults_render_jwt_unverified(self):
        data = settings_data()

        assert data["OMNI_EVENTS_PRINCIPAL_SOURCE"] == "jwtUnverified"

    def test_empty_value_renders_jwt_unverified(self):
        data = settings_data("principalSource=")

        assert data["OMNI_EVENTS_PRINCIPAL_SOURCE"] == "jwtUnverified"

    def test_deployment_values_render_jwt_unverified(self, deployment_data):
        # OpenID configuration alone no longer selects jwt: the deployments
        # set no principalSource and trust the upstream verifier.
        assert deployment_data["OMNI_EVENTS_PRINCIPAL_SOURCE"] == "jwtUnverified"

    def test_explicit_value_is_used(self):
        data = settings_data(*JWT)

        assert data["OMNI_EVENTS_PRINCIPAL_SOURCE"] == "jwt"

    @pytest.mark.parametrize("value", ["bogus", "JWT", "true"])
    def test_unknown_value_fails_render(self, value):
        error = render_error(f"principalSource={value}")

        assert f'principalSource "{value}" is not one of' in error


class TestJwtAudiences:
    def test_renders_the_default_client_id(self):
        data = settings_data(*JWT)

        assert data["OMNI_EVENTS_JWT_AUDIENCES"] == "default-client"

    def test_appends_the_default_client_id_to_additional_audiences(self):
        data = settings_data(*JWT, "openId.additionalJwtAudience[0]=extra")

        assert data["OMNI_EVENTS_JWT_AUDIENCES"] == "extra,default-client"

    def test_additional_audience_alone_is_an_audience(self):
        data = settings_data(
            "principalSource=jwt", *URI_ONLY, "openId.additionalJwtAudience[0]=extra"
        )

        assert data["OMNI_EVENTS_JWT_AUDIENCES"] == "extra"

    def test_trims_each_audience(self):
        data = settings_data(
            "principalSource=jwt",
            *URI_ONLY,
            "openId.clientRegistrations[0].name=default",
            "openId.clientRegistrations[0].clientId= default-client ",
        )

        assert data["OMNI_EVENTS_JWT_AUDIENCES"] == "default-client"

    def test_blank_client_id_is_not_an_audience(self):
        error = render_error(
            "principalSource=jwt",
            *URI_ONLY,
            "openId.clientRegistrations[0].name=default",
            set_string=("openId.clientRegistrations[0].clientId= ",),
        )

        assert JWT_AUDIENCE_MESSAGE in error

    def test_non_default_client_is_not_an_audience(self):
        error = render_error(
            "principalSource=jwt",
            *URI_ONLY,
            "openId.clientRegistrations[0].name=other",
            "openId.clientRegistrations[0].clientId=other-client",
        )

        assert JWT_AUDIENCE_MESSAGE in error

    def test_second_default_client_fails_render(self):
        error = render_error(
            *JWT,
            "openId.clientRegistrations[1].name=default",
            "openId.clientRegistrations[1].clientId=other-client",
        )

        assert 'more than one entry named "default"' in error

    def test_deployment_values_render_no_audiences(self, deployment_data):
        # jwtUnverified does not check the audience, so none is rendered.
        assert deployment_data["OMNI_EVENTS_JWT_AUDIENCES"] == ""

    def test_absent_additional_audience_adds_nothing(self):
        # --set key=null removes the key, so this covers an absent value.
        data = settings_data(*JWT, "openId.additionalJwtAudience=null")

        assert data["OMNI_EVENTS_JWT_AUDIENCES"] == "default-client"

    def test_empty_string_additional_audience_adds_nothing(self):
        data = settings_data(*JWT, "openId.additionalJwtAudience=")

        assert data["OMNI_EVENTS_JWT_AUDIENCES"] == "default-client"

    def test_plain_string_additional_audience_fails_render(self):
        error = render_error(*JWT, "openId.additionalJwtAudience=extra")

        assert AUDIENCE_KIND_MESSAGE in error

    def test_plain_string_additional_audience_fails_render_when_disabled(self):
        # The audiences are not rendered for disabled, but the mistyped value
        # still fails rather than lying in wait for a later mode change.
        error = render_error(
            "principalSource=disabled", "openId.additionalJwtAudience=extra"
        )

        assert AUDIENCE_KIND_MESSAGE in error


class TestOpenIdConfigurationUri:
    def test_explicit_jwt_renders_the_uri(self):
        data = settings_data(*JWT)

        assert data["OMNI_EVENTS_OPENID_CONFIGURATION_URI"] == (
            "https://idp.example.com/.well-known/openid-configuration"
        )

    def test_deployment_values_render_no_uri(self, deployment_data):
        # jwtUnverified does not fetch the provider's keys, so the URI is
        # rendered only for jwt and opaque.
        assert deployment_data["OMNI_EVENTS_OPENID_CONFIGURATION_URI"] == ""


class TestValidateAuthSettings:
    """Each mode's requirements fail the render, as the service would at startup."""

    @pytest.mark.parametrize(
        ("values", "message"),
        [
            (
                ("principalSource=jwt",),
                "principalSource jwt needs openId.openIdConfigurationUri",
            ),
            (("principalSource=jwt", *URI_ONLY), JWT_AUDIENCE_MESSAGE),
            (
                ("principalSource=opaque",),
                "principalSource opaque needs openId.openIdConfigurationUri",
            ),
            (
                ("principalSource=userInfoService", "userInfoService.uri="),
                "principalSource userInfoService needs userInfoService.uri",
            ),
            (
                ("principalSource=disabled", "permissions.enabled=true"),
                "permissions.enabled requires an authenticated caller",
            ),
            (
                ("permissions.enabled=true", "permissions.endpoint="),
                "permissions.enabled needs permissions.endpoint",
            ),
        ],
        ids=[
            "jwt-without-uri",
            "jwt-without-audience",
            "opaque-without-uri",
            "user-info-service-without-uri",
            "disabled-with-permissions",
            "permissions-without-endpoint",
        ],
    )
    def test_unmet_requirement_fails_render(self, values, message):
        assert message in render_error(*values)

    @pytest.mark.parametrize(
        "values",
        [("principalSource=disabled",), ("permissions.endpoint=",)],
        ids=["disabled", "without-endpoint"],
    )
    def test_quoted_false_permissions_pass_the_permissions_checks(self, values):
        # pydantic reads the rendered "false" as false, so the guards must
        # too; Go template truthiness would read the quoted string as true.
        output = render(
            *values,
            show_only=SETTINGS_CONFIGMAP_TEMPLATE,
            set_string=("permissions.enabled=false",),
        )

        assert _configmap_value(output, "OMNI_EVENTS_PERMISSIONS_ENABLED") == "false"

    @pytest.mark.parametrize(
        ("values", "message"),
        [
            (
                ("principalSource=disabled",),
                "permissions.enabled requires an authenticated caller",
            ),
            (
                ("permissions.endpoint=",),
                "permissions.enabled needs permissions.endpoint",
            ),
        ],
        ids=["disabled", "without-endpoint"],
    )
    @pytest.mark.parametrize("spelling", ["yes", "TRUE", "y"])
    def test_permissions_spelled_as_a_string_fail_render(
        self, values, message, spelling
    ):
        # pydantic reads these as true, in any case, so the guards must too.
        error = render_error(*values, set_string=(f"permissions.enabled={spelling}",))

        assert message in error

    def test_unreadable_permissions_spelling_passes_the_checks(self):
        # A spelling the service cannot read does not count as enabled here;
        # the service refuses it at startup.
        result = render_raw(
            "principalSource=disabled",
            show_only=SETTINGS_CONFIGMAP_TEMPLATE,
            set_string=("permissions.enabled=maybe",),
        )

        assert result.returncode == 0, result.stderr


class TestCorsAllowOrigins:
    def test_default_render_lists_no_origins(self):
        output = render()
        assert _configmap_value(output, "OMNI_EVENTS_CORS_ALLOW_ORIGINS") == "[]"

    def test_null_renders_no_origins(self):
        data = settings_data("rest.corsAllowOrigins=null")

        assert data["OMNI_EVENTS_CORS_ALLOW_ORIGINS"] == "[]"

    def test_origins_render_as_a_json_array(self):
        data = settings_data(
            "rest.corsAllowOrigins={https://a.example.com,https://b.example.com}"
        )

        assert json.loads(data["OMNI_EVENTS_CORS_ALLOW_ORIGINS"]) == [
            "https://a.example.com",
            "https://b.example.com",
        ]

    def test_plain_string_fails_render(self):
        result = render_raw("rest.corsAllowOrigins=https://a.example.com")

        assert "rest.corsAllowOrigins must be a YAML list" in result.stderr

    @pytest.mark.parametrize("origin", ["*", "null", " NULL "])
    def test_refused_origin_fails_render(self, origin):
        result = render_raw(set_string=(f"rest.corsAllowOrigins[0]={origin}",))

        assert f'must not contain "{origin}"' in result.stderr

    def test_refused_origin_among_valid_ones_fails_render(self):
        result = render_raw("rest.corsAllowOrigins={https://a.example.com,*}")

        assert 'must not contain "*"' in result.stderr

    def test_yaml_null_entry_fails_render(self):
        result = render_raw("rest.corsAllowOrigins={null}")

        assert "rest.corsAllowOrigins contains a YAML null" in result.stderr


def _log_level_message(key: str, given: str) -> str:
    """The start of the render error for a value that is not a log level."""
    return (
        f'{key} "{given}" is not a log level. '
        "Use one of DEBUG, INFO, WARNING, ERROR, CRITICAL"
    )


class TestLogLevel:
    """OMNI_EVENTS_LOG_LEVEL follows observability.logging.level.

    The deprecated top-level logging.level still applies when the
    observability key is empty, so values written for earlier chart versions
    keep their level. Whichever key supplies it, the value is trimmed,
    upper-cased and alias-mapped (WARN, FATAL and NOTSET become WARNING,
    CRITICAL and DEBUG), then validated: anything else fails the render with
    a message that names the key, so a bad level never reaches the pod.
    """

    def test_default_render_is_info(self):
        assert settings_data()[ENV_LOG_LEVEL] == "INFO"

    def test_follows_observability_logging_level(self):
        data = settings_data("observability.logging.level=DEBUG")

        assert data[ENV_LOG_LEVEL] == "DEBUG"

    def test_deprecated_logging_level_applies_when_observability_is_empty(self):
        assert settings_data("logging.level=WARNING")[ENV_LOG_LEVEL] == "WARNING"

    def test_observability_logging_level_wins_over_deprecated_key(self):
        data = settings_data(
            "observability.logging.level=DEBUG", "logging.level=WARNING"
        )

        assert data[ENV_LOG_LEVEL] == "DEBUG"

    @pytest.mark.parametrize(
        "null_value",
        ["observability.logging=null", "observability.logging.level=null"],
    )
    def test_null_observability_logging_falls_back_to_deprecated_key(self, null_value):
        data = settings_data(null_value, "logging.level=WARNING")

        assert data[ENV_LOG_LEVEL] == "WARNING"

    @pytest.mark.parametrize(
        "null_value",
        [
            "observability.logging=null",
            "observability.logging.level=null",
            "logging=null",
        ],
    )
    def test_null_value_renders_info(self, null_value):
        assert settings_data(null_value)[ENV_LOG_LEVEL] == "INFO"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("debug", "DEBUG"),
            ("info", "INFO"),
            ("warning", "WARNING"),
            ("error", "ERROR"),
            ("critical", "CRITICAL"),
            ("Debug", "DEBUG"),
            ("wArNiNg", "WARNING"),
        ],
    )
    def test_any_case_renders_the_upper_case_name(self, value, expected):
        # Python logging accepts only the upper-case names, so a lowercase
        # level rendered as given would crash-loop the pod.
        data = settings_data(f"observability.logging.level={value}")

        assert data[ENV_LOG_LEVEL] == expected

    def test_surrounding_whitespace_is_trimmed(self):
        # --set-string passes the padded value through as a string.
        data = settings_data(set_string=("observability.logging.level= debug ",))

        assert data[ENV_LOG_LEVEL] == "DEBUG"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("warn", "WARNING"), ("FATAL", "CRITICAL"), ("notset", "DEBUG")],
    )
    def test_python_alias_renders_the_canonical_name(self, value, expected):
        # uvicorn refuses the aliases Python logging accepts, so they are
        # mapped to the names both consumers accept.
        data = settings_data(f"observability.logging.level={value}")

        assert data[ENV_LOG_LEVEL] == expected

    @pytest.mark.parametrize("value", ["warning", "warn"])
    def test_deprecated_logging_level_is_normalized_too(self, value):
        assert settings_data(f"logging.level={value}")[ENV_LOG_LEVEL] == "WARNING"

    @pytest.mark.parametrize("value", ["0", "false"])
    def test_falsy_non_string_value_renders_info(self, value):
        # Plain --set makes these an int64 0 and a bool false, which the
        # default chain treats as unset. Stringifying before that chain would
        # turn them into the truthy strings "0" and "false" and fail the render.
        data = settings_data(f"observability.logging.level={value}")

        assert data[ENV_LOG_LEVEL] == "INFO"

    @pytest.mark.parametrize(
        ("value", "given"),
        [
            ("verbose", "verbose"),
            ("DEBUGG", "DEBUGG"),
            # Plain --set makes these an int64 and a bool.
            ("10", "10"),
            ("true", "true"),
            # uvicorn accepts TRACE, but Python logging refuses it.
            ("TRACE", "TRACE"),
            # The comma is escaped so --set keeps it in the value.
            (
                "info\\,event_aggregation_service=debug",
                "info,event_aggregation_service=debug",
            ),
        ],
        ids=[
            "misspelling",
            "misspelled-name",
            "number",
            "bool",
            "uvicorn-trace",
            "per-module-directive",
        ],
    )
    def test_value_that_is_not_a_log_level_fails_render(self, value, given):
        error = render_error(f"observability.logging.level={value}")

        assert _log_level_message("observability.logging.level", given) in error

    def test_whitespace_only_value_fails_render(self):
        # Trimming happens after the default chain, so a whitespace-only value
        # is a given value that trims to nothing, not an unset one.
        error = render_error(set_string=("observability.logging.level=   ",))

        assert _log_level_message("observability.logging.level", "   ") in error

    @pytest.mark.parametrize(
        "extra_set",
        [
            ("logging.level=verbose",),
            ("observability.logging.level=0", "logging.level=verbose"),
        ],
        ids=["deprecated-key-alone", "observability-key-falsy"],
    )
    def test_failure_names_the_deprecated_key_when_it_supplied_the_value(
        self, extra_set
    ):
        error = render_error(*extra_set)

        # The lookbehind keeps "observability.logging.level ..." from matching:
        # that message contains the deprecated key's message as a substring.
        assert re.search(
            r"(?<!\.)" + re.escape(_log_level_message("logging.level", "verbose")),
            error,
        )


class GrpcServicerToggle(NamedTuple):
    """One gRPC servicer switch: its env var, values key and settings field."""

    env: str
    values_key: str
    field: str


GRPC_SERVICER_TOGGLES = [
    GrpcServicerToggle(
        "OMNI_EVENTS_GRPC_HEALTH_CHECKING_ENABLED",
        "service.grpc.healthCheckingEnabled",
        "grpc_health_checking_enabled",
    ),
    GrpcServicerToggle(
        "OMNI_EVENTS_GRPC_REFLECTION_ENABLED",
        "service.grpc.reflectionEnabled",
        "grpc_reflection_enabled",
    ),
    GrpcServicerToggle(
        "OMNI_EVENTS_GRPC_CAPABILITIES_ENABLED",
        "service.grpc.capabilitiesEnabled",
        "grpc_capabilities_enabled",
    ),
]

GRPC_SERVICER_TOGGLE_IDS = ["health-checking", "reflection", "capabilities"]


def _toggle_off_values(toggle: GrpcServicerToggle) -> tuple[str, ...]:
    """The values that turn one toggle off and still render.

    The chart refuses health checking off while a probe uses gRPC health, so
    every toggle's off render also moves both probes to httpGet. The probes
    are not settings, so the other two toggles render the same with or
    without them.
    """
    return (f"{toggle.values_key}=false", *HTTP_HEALTH_PROBES)


@pytest.mark.parametrize("toggle", GRPC_SERVICER_TOGGLES, ids=GRPC_SERVICER_TOGGLE_IDS)
class TestGrpcServicerToggles:
    """Each gRPC servicer switch is set through its own values key.

    The service reads each switch from notification-common's CommonSettings,
    whose default is on, so the chart's default must render on too. The rows
    must be quoted (a ConfigMap value must be a string) and must carry an
    explicit false through, which a `| default true` would swallow.
    """

    def test_default_render_carries_the_key(self, default_data, toggle):
        assert toggle.env in default_data

    def test_default_render_is_true(self, default_data, toggle):
        # The chart's default spelling: the lower-case `true` the values file
        # holds, not a hard-coded literal such as "True".
        assert default_data[toggle.env] == "true"

    def test_follows_its_own_values_key(self, toggle):
        # Fails a literal, a `| default true`, and a row wired to another
        # toggle's key, all of which would leave this row at "true".
        data = settings_data(*_toggle_off_values(toggle))

        assert data[toggle.env] == "false"

    def test_default_render_is_a_string(self, default_data, toggle):
        # An unquoted row loads as a YAML bool, which Kubernetes refuses in a
        # ConfigMap's data.
        assert isinstance(default_data[toggle.env], str)

    def test_common_settings_load_the_rendered_off_value(self, monkeypatch, toggle):
        # The rendered key must be the one pydantic-settings reads: a
        # misspelled name is silently ignored and the field keeps its default,
        # which is True.
        apply_rendered_data(monkeypatch, *_toggle_off_values(toggle))

        assert getattr(CommonSettings(), toggle.field) is False


# Every settings field the service reads from the environment: its own Settings
# (which extends CommonSettings) and the library's AuthSettings.
DECLARED_SETTINGS = set(Settings.model_fields) | set(AuthSettings.model_fields)

# The settings ConfigMap's conditional rows are the observability ones: the
# signal rows replace the deprecated telemetry rows while either signal is on,
# each endpoint row is rendered only under its own signal, and the access-record
# header map row only while access records are on, and each operation-filter
# row only while its list is set. Every branch is scanned: the default and
# legacy-on renders take the telemetry branch, the three signal renders take
# each combination of the observability branch, and the two all-signals-on
# renders also turn access records on, one with the include list set and one
# with the exclude list, as the two lists cannot render together.
RENDERS = {
    "default": (),
    "legacy-on": LEGACY_TELEMETRY_ON,
    "metrics-only": METRICS_ON,
    "tracing-only": TRACING_ON,
    "all-signals-on": ALL_SIGNALS_ON,
    "all-signals-on-exclude": ALL_SIGNALS_ON_EXCLUDE,
}


def _undeclared_keys(data: dict) -> list[str]:
    """The rendered keys that name no declared settings field."""
    return sorted(
        key
        for key in data
        if key.removeprefix(ENV_PREFIX).lower() not in DECLARED_SETTINGS
    )


class TestEveryRenderedKeyIsADeclaredSetting:
    """Every rendered ConfigMap key is read by the service.

    pydantic-settings reads only declared field names, so a misspelled or
    stale key renders cleanly and is ignored, and its setting keeps the
    library default. This chart once rendered
    OMNI_EVENTS_GRPC_HEALTH_CHECKING_ENABLE, missing the trailing D, so the
    switch it was meant to set always kept its default. A per-row test catches
    a misspelled new row but not a stale row left beside it; this scan catches
    both.
    """

    @pytest.mark.parametrize("values", list(RENDERS.values()), ids=list(RENDERS))
    def test_no_rendered_key_is_undeclared(self, values):
        assert _undeclared_keys(settings_data(*values)) == []
