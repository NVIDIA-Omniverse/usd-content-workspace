# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Helm-template pins for the service's RabbitMQ management API settings.

With its `rabbitmq.managementApi.enabled` switch on, the service reads a
durable queue's bindings (and the dead-letter queue's settings) through the
RabbitMQ management API, with a read-only credential of the service's own. The
chart carries four things for it, and this module pins each:

- **The switch** renders into the settings ConfigMap as
  `OMNI_EVENTS_RABBITMQ_MANAGEMENT_ENABLED`, off by default, read the way the
  service reads a bool; a value the service could not read fails the render.
  With it off, nothing below renders and no management value is required.
- **The URL** renders into the settings ConfigMap as
  `OMNI_EVENTS_RABBITMQ_MANAGEMENT_URL`, from `rabbitmq.managementApi.baseUrl`
  or, when that is empty, from `policyHook.managementApi.baseUrl`.
- **The credential** reaches the pod as two `secretKeyRef` env rows on the
  Secret `rabbitmq.managementApi.existingSecret` names, and the pod template
  carries a checksum of that Secret so a changed credential rolls the pods.
- **The render guard** (`validateManagementApiSettings`) fails the render,
  while the switch is on, without a URL or a Secret, on a URL shape the
  service would refuse, and when the Secret is the policy hook's policymaker
  Secret, whether or not the hook is on -- so a release that would crash-loop
  at startup, or hand the service a write-capable credential, never installs.
  The guard is never stricter than the service: every URL the service's
  startup check accepts has to render, which `TestManagementUrlShape` checks
  against that check itself.

Every render goes through `disable_policy_hook`. `_render_result` and
`_render_with_url` then add the shared `MANAGEMENT_API_ARGS`, which turn the
switch on with values; a test's own `--set` lands after them and wins, and
`_render_with_url`'s `--set-literal` lands after every `--set`.
`_default_render_result` adds nothing, so it renders the switch at its
default. The service-side startup check these values feed is pinned in
`tests/app/config/settings/test_settings_validation.py`.
"""

import itertools
import random
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from notification_common.errors.errors import ServerError

from app.config import settings as settings_module
from app.config.settings import ENV_PREFIX, Settings
from tests.helm.conftest import (
    MANAGEMENT_API_ARGS,
    POLICY_HOOK_ENABLE_ARGS,
    POLICY_HOOK_SECRET,
    POLICY_HOOK_URL,
    disable_policy_hook,
    use_as_environment,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CHART_PATH = REPO_ROOT / "helm" / "event-consumer-service"
CHECKOV_VALUES = REPO_ROOT / "helm" / "checkov-values.yaml"
LOCAL_VALUES = REPO_ROOT / "helm" / "local-values.yaml"

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)

ENABLED_ENV = "OMNI_EVENTS_RABBITMQ_MANAGEMENT_ENABLED"
URL_ENV = "OMNI_EVENTS_RABBITMQ_MANAGEMENT_URL"
USERNAME_ENV = "OMNI_EVENTS_RABBITMQ_MANAGEMENT_USERNAME"
PASSWORD_ENV = "OMNI_EVENTS_RABBITMQ_MANAGEMENT_PASSWORD"

# The values MANAGEMENT_API_ARGS supplies to the switched-on renders, read back
# from it so the two cannot drift.
SHARED_VALUES = dict(arg.split("=", 1) for arg in MANAGEMENT_API_ARGS if arg != "--set")
SHARED_URL = SHARED_VALUES["rabbitmq.managementApi.baseUrl"]
SHARED_SECRET = SHARED_VALUES["rabbitmq.managementApi.existingSecret.name"]

HOOK_URL = POLICY_HOOK_URL
HOOK_SECRET = POLICY_HOOK_SECRET
SERVICE_URL = "http://service-broker.example.com:15672"

# A configured, enabled policy hook. The hook's own guard needs both values.
HOOK_ON = POLICY_HOOK_ENABLE_ARGS

CHECKSUM_ANNOTATION = "checksum/management-api-secret"

# Every render here names its release "ec". The chart renders two Deployments:
# the service, named after the release (one Deployment serving both the gRPC
# and the REST port), and the autoscaler beside it.
RELEASE = "ec"
SERVICE_DEPLOYMENT = f"{RELEASE}-event-consumer-service"


def _default_render_result(
    *extra_set: str, set_string: tuple[str, ...] = ()
) -> subprocess.CompletedProcess:
    """Render with the hook off and no management API value of the service's."""
    args = ["helm", "template", RELEASE, str(CHART_PATH), "--namespace", "storage-api"]
    disable_policy_hook(args)
    for kv in extra_set:
        args.extend(["--set", kv])
    for kv in set_string:
        args.extend(["--set-string", kv])
    return subprocess.run(args, capture_output=True, text=True)


def _render_result(*extra_set: str) -> subprocess.CompletedProcess:
    """Render with the hook off and the management API switch on, with values."""
    return _default_render_result(*MANAGEMENT_API_ARGS[1::2], *extra_set)


def _render_with_url(
    url: str, *extra_set: str, key: str = "rabbitmq.managementApi.baseUrl"
) -> subprocess.CompletedProcess:
    """Render with ``key`` set to ``url`` exactly as written.

    `--set-literal` takes the value as written -- no splitting on commas, no
    escapes -- so whitespace and non-ASCII characters reach the template
    intact, and helm applies it after every `--set`, so it wins over the
    shared `MANAGEMENT_API_ARGS` URL.
    """
    args = ["helm", "template", RELEASE, str(CHART_PATH), "--namespace", "storage-api"]
    disable_policy_hook(args)
    args.extend(MANAGEMENT_API_ARGS)
    for kv in extra_set:
        args.extend(["--set", kv])
    args.extend(["--set-literal", f"{key}={url}"])
    return subprocess.run(args, capture_output=True, text=True)


def _service_refusal(url: str) -> str | None:
    """
    What the service's startup check says about ``url`` with the management
    API switch on: its refusal message, or None when it accepts the URL. The
    rest of the configuration is the suite's, which the check accepts.
    """
    candidate = settings_module.settings.model_copy(
        update={"rabbitmq_management_url": url, "rabbitmq_management_enabled": True}
    )
    try:
        candidate.require_rabbitmq_management_settings()
    except ServerError as exc:
        return str(exc)
    return None


def _render_with_values_file(values_file: Path) -> subprocess.CompletedProcess:
    """Render with one checked-in values file and nothing else."""
    args = ["helm", "template", RELEASE, str(CHART_PATH), "--namespace", "storage-api"]
    args.extend(["-f", str(values_file)])
    return subprocess.run(args, capture_output=True, text=True)


def _stdout(result: subprocess.CompletedProcess) -> str:
    assert (
        result.returncode == 0
    ), f"helm template failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    return result.stdout


def _render_error(result: subprocess.CompletedProcess) -> str:
    assert result.returncode != 0, f"expected the render to fail:\n{result.stdout}"
    return result.stderr


def _documents(output: str) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(output) if doc]


def _settings_data(output: str) -> dict[str, str]:
    (configmap,) = [
        doc
        for doc in _documents(output)
        if doc["kind"] == "ConfigMap" and doc["metadata"]["name"].endswith("-settings")
    ]
    return configmap["data"]


def _service_deployment(output: str) -> dict:
    """
    The Deployment that runs the service, picked by name rather than by the
    rows under test, so a render that dropped those rows still finds it.
    """
    (deployment,) = [
        doc
        for doc in _documents(output)
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] == SERVICE_DEPLOYMENT
    ]
    return deployment


def _env_row(deployment: dict, name: str) -> dict:
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    (row,) = [env for env in container["env"] if env["name"] == name]
    return row


def _management_url(*extra_set: str) -> str:
    return _settings_data(_stdout(_render_result(*extra_set)))[URL_ENV]


def _pod_annotations(deployment: dict) -> dict:
    return deployment["spec"]["template"]["metadata"]["annotations"]


def _env_names(deployment: dict) -> set[str]:
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    return {env["name"] for env in container["env"]}


class TestTheDefaultRender:
    """
    With the switch at its default, off, the chart renders with no management
    API value at all, and renders nothing of the service's management API but
    the switch itself.
    """

    @pytest.fixture(scope="class")
    def output(self) -> str:
        return _stdout(_default_render_result())

    def test_renders_with_no_management_value(self):
        assert _default_render_result().returncode == 0

    def test_renders_the_switch_off(self, output):
        assert _settings_data(output)[ENABLED_ENV] == "false"

    def test_renders_no_url(self, output):
        assert URL_ENV not in _settings_data(output)

    @pytest.mark.parametrize("env_name", [USERNAME_ENV, PASSWORD_ENV])
    def test_maps_no_credential_into_the_pod(self, output, env_name):
        assert env_name not in _env_names(_service_deployment(output))

    def test_carries_no_checksum_of_a_management_secret(self, output):
        # Ungated, the lookup of an empty Secret name would return every Secret
        # in the namespace and roll the pods on any Secret change.
        annotations = _pod_annotations(_service_deployment(output))

        assert CHECKSUM_ANNOTATION not in annotations

    def test_management_values_set_with_the_switch_off_are_inert(self):
        # A URL the guard would refuse, and the policy hook's own Secret: with
        # the switch off neither is read, so neither fails the render.
        result = _default_render_result(
            "rabbitmq.managementApi.baseUrl=ftp://ignored",
            f"rabbitmq.managementApi.existingSecret.name={HOOK_SECRET}",
            *HOOK_ON,
        )

        assert result.returncode == 0, result.stderr

    def test_management_values_set_with_the_switch_off_render_no_url(self):
        data = _settings_data(
            _stdout(
                _default_render_result(
                    f"rabbitmq.managementApi.baseUrl={SERVICE_URL}",
                    "rabbitmq.managementApi.existingSecret.name=a-reader",
                )
            )
        )

        assert URL_ENV not in data


class TestManagementApiEnabled:
    """
    The switch renders as given and is read the way the service reads a
    bool; a value the service could not read fails the render.
    """

    @pytest.mark.parametrize("value", ["false", "0", "False", "no", "off"], ids=str)
    def test_a_quoted_false_value_is_off(self, value):
        data = _settings_data(
            _stdout(
                _default_render_result(
                    set_string=(f"rabbitmq.managementApi.enabled={value}",)
                )
            )
        )

        assert URL_ENV not in data

    @pytest.mark.parametrize("value", ["false", "0"], ids=str)
    def test_a_quoted_false_value_renders_as_given(self, value):
        data = _settings_data(
            _stdout(
                _default_render_result(
                    set_string=(f"rabbitmq.managementApi.enabled={value}",)
                )
            )
        )

        assert data[ENABLED_ENV] == value

    @pytest.mark.parametrize("value", ["true", "True", "1", "yes"], ids=str)
    def test_a_true_value_is_on(self, value):
        data = _settings_data(
            _stdout(_render_result(f"rabbitmq.managementApi.enabled={value}"))
        )

        assert data[URL_ENV] == SHARED_URL

    def test_an_empty_value_is_off(self):
        data = _settings_data(
            _stdout(_default_render_result("rabbitmq.managementApi.enabled="))
        )

        assert (data[ENABLED_ENV], URL_ENV in data) == ("false", False)

    def test_a_null_value_is_off(self):
        data = _settings_data(
            _stdout(_default_render_result("rabbitmq.managementApi.enabled=null"))
        )

        assert (data[ENABLED_ENV], URL_ENV in data) == ("false", False)

    def test_an_unreadable_value_fails_naming_the_key(self):
        error = _render_error(
            _default_render_result("rabbitmq.managementApi.enabled=maybe")
        )

        assert 'rabbitmq.managementApi.enabled must be true or false (got "maybe")' in (
            error
        )

    @pytest.mark.parametrize(
        "value, expected",
        [("true", True), ("false", False), ("0", False), ("yes", True)],
        ids=["true", "false", "0", "yes"],
    )
    def test_the_service_reads_the_rendered_value(self, monkeypatch, value, expected):
        # Through the environment: the service's Settings ignores init
        # arguments as a settings source.
        data = _settings_data(
            _stdout(
                _default_render_result(
                    *MANAGEMENT_API_ARGS[1::2],
                    set_string=(f"rabbitmq.managementApi.enabled={value}",),
                )
            )
        )
        use_as_environment(monkeypatch, {ENABLED_ENV: data[ENABLED_ENV]})

        assert Settings().rabbitmq_management_enabled is expected


class TestManagementUrl:
    def test_renders_the_configured_url(self):
        assert _management_url() == SHARED_URL

    def test_an_empty_url_falls_back_to_the_policy_hooks(self):
        # A broker URL already set for the hook is not configured twice.
        url = _management_url(
            "rabbitmq.managementApi.baseUrl=",
            f"policyHook.managementApi.baseUrl={HOOK_URL}",
        )

        assert url == HOOK_URL

    def test_an_explicit_url_overrides_the_policy_hooks(self):
        # For when the service pods reach the API at a different address from
        # the hook Job.
        url = _management_url(
            f"rabbitmq.managementApi.baseUrl={SERVICE_URL}",
            f"policyHook.managementApi.baseUrl={HOOK_URL}",
        )

        assert url == SERVICE_URL

    def test_the_credential_stays_out_of_the_configmap(self):
        data = _settings_data(_stdout(_render_result()))

        assert {USERNAME_ENV, PASSWORD_ENV} & set(data) == set()


class TestManagementCredential:
    @pytest.fixture(scope="class")
    def deployment(self) -> dict:
        return _service_deployment(_stdout(_render_result()))

    @pytest.mark.parametrize(
        "env_name, key",
        [(USERNAME_ENV, "username"), (PASSWORD_ENV, "password")],
        ids=["username", "password"],
    )
    def test_maps_the_secret_key_into_the_pod(self, deployment, env_name, key):
        assert _env_row(deployment, env_name) == {
            "name": env_name,
            "valueFrom": {"secretKeyRef": {"name": SHARED_SECRET, "key": key}},
        }

    @pytest.mark.parametrize(
        "env_name, values_key",
        [
            (USERNAME_ENV, "rabbitmq.managementApi.existingSecret.usernameKey"),
            (PASSWORD_ENV, "rabbitmq.managementApi.existingSecret.passwordKey"),
        ],
        ids=["username", "password"],
    )
    def test_honors_a_custom_secret_key(self, env_name, values_key):
        deployment = _service_deployment(
            _stdout(_render_result(f"{values_key}=custom-key"))
        )

        assert _env_row(deployment, env_name)["valueFrom"]["secretKeyRef"] == {
            "name": SHARED_SECRET,
            "key": "custom-key",
        }

    def test_the_pod_template_carries_a_checksum_of_the_secret(self, deployment):
        # Read with `lookup`, which `helm template` cannot resolve, so only the
        # annotation's presence is checkable here.
        annotations = _pod_annotations(deployment)

        assert CHECKSUM_ANNOTATION in annotations

    def test_renders_the_switch_on(self):
        data = _settings_data(_stdout(_render_result()))

        assert data[ENABLED_ENV] == "true"

    def test_every_rendered_variable_is_a_settings_field(self):
        # pydantic-settings silently ignores a mis-spelled variable, which
        # would leave the setting empty and the service refusing to start.
        rendered = {ENABLED_ENV, URL_ENV, USERNAME_ENV, PASSWORD_ENV}
        fields = {f"{ENV_PREFIX}{name}".upper() for name in Settings.model_fields}

        assert rendered - fields == set()


class TestValidateManagementApiSettings:
    """The guard, which runs only with the switch on."""

    def test_the_switch_on_with_no_value_fails_on_the_url(self):
        error = _render_error(
            _default_render_result("rabbitmq.managementApi.enabled=true")
        )

        assert "rabbitmq.managementApi.baseUrl is required" in error

    def test_the_switch_on_with_only_a_url_fails_on_the_secret(self):
        error = _render_error(
            _default_render_result(
                "rabbitmq.managementApi.enabled=true",
                f"rabbitmq.managementApi.baseUrl={SERVICE_URL}",
            )
        )

        assert "rabbitmq.managementApi.existingSecret.name is required" in error

    def test_the_switch_on_falls_back_to_the_policy_hooks_url(self):
        # Only the URL is shared, never the credential: the switch alone
        # decides whether the service uses the API.
        data = _settings_data(
            _stdout(
                _default_render_result(
                    "rabbitmq.managementApi.enabled=true",
                    "rabbitmq.managementApi.existingSecret.name=a-reader",
                    f"policyHook.managementApi.baseUrl={HOOK_URL}",
                )
            )
        )

        assert data[URL_ENV] == HOOK_URL

    def test_a_render_without_a_url_fails(self):
        error = _render_error(
            _render_result(
                "rabbitmq.managementApi.baseUrl=",
                "policyHook.managementApi.baseUrl=",
            )
        )

        assert "rabbitmq.managementApi.baseUrl is required" in error

    def test_a_render_without_a_secret_fails(self):
        error = _render_error(
            _render_result("rabbitmq.managementApi.existingSecret.name=")
        )

        assert "rabbitmq.managementApi.existingSecret.name is required" in error

    def test_a_render_with_the_policymaker_secret_fails(self):
        error = _render_error(
            _render_result(
                *HOOK_ON, f"rabbitmq.managementApi.existingSecret.name={HOOK_SECRET}"
            )
        )

        assert "must not be the policy hook's Secret" in error

    def test_a_separate_secret_renders_with_the_hook_on(self):
        result = _render_result(*HOOK_ON)

        assert result.returncode == 0, result.stderr

    def test_the_policymaker_secret_is_refused_with_the_hook_off(self):
        # A Secret named for the policy hook holds a policymaker credential
        # whether or not the hook runs in this release.
        error = _render_error(
            _render_result(
                f"policyHook.managementApi.existingSecret.name={SHARED_SECRET}"
            )
        )

        assert "must not be the policy hook's Secret" in error


# URLs the service's startup check accepts, which the chart therefore has to
# render: the render guard must never be stricter than the service.
ACCEPTED_URLS = [
    pytest.param("http://rabbitmq:15672", id="host-and-port"),
    pytest.param("https://broker.example.com:15671/rabbitmq/", id="port-and-path"),
    pytest.param("http://[::1]:15672", id="ipv6-host"),
    pytest.param("HTTPS://Broker.Example.com", id="upper-case-scheme"),
    pytest.param("  http://rabbitmq:15672  ", id="surrounding-spaces"),
    pytest.param("\u00a0http://rabbitmq:15672", id="leading-nbsp"),
    pytest.param("\u2003http://rabbitmq:15672", id="leading-em-space"),
    pytest.param("\u0085http://rabbitmq:15672", id="leading-next-line"),
    pytest.param("\u3000http://rabbitmq:15672", id="leading-ideographic-space"),
    pytest.param("ht\ttp://rabbitmq:15672", id="tab-in-scheme"),
    pytest.param("http://h/a@b", id="at-sign-in-path"),
]

# The one shape the chart lets through that the service refuses: a regex
# cannot tell a numeric port from any other text after the colon, so the port
# is left to the startup check, which names the variable.
SERVICE_ONLY_REJECTED_URL = "http://h:abc"

# URLs both checks refuse, with the reason the chart gives. Each carries the
# marker "leaky", so a message that echoed the URL would carry it too.
REJECTED_URLS = [
    pytest.param("ftp://leaky-host", "must be an http or https URL", id="ftp"),
    pytest.param("leaky-host:15672", "must be an http or https URL", id="no-scheme"),
    pytest.param("http:///leaky-path", "has no host name", id="empty-authority"),
    pytest.param("http://:15672/leaky", "has no host name", id="port-only"),
    pytest.param(
        "http://leaky-user:leaky-pw@h", "must not carry credentials", id="userinfo"
    ),
    pytest.param(
        "http://@leaky-host", "must not carry credentials", id="empty-userinfo"
    ),
    pytest.param(
        "http://leaky-host?x=1", "must not carry a query or a fragment", id="query"
    ),
    pytest.param(
        "http://leaky-host#f", "must not carry a query or a fragment", id="fragment"
    ),
    pytest.param(
        "http://leaky-host?", "must not carry a query or a fragment", id="bare-query"
    ),
    pytest.param(
        "\u200bhttp://leaky-host",
        "must be an http or https URL",
        id="leading-zero-width-space",
    ),
    pytest.param(
        "\u00a0ftp://leaky-host", "must be an http or https URL", id="nbsp-then-ftp"
    ),
]


def _sampled_accepted_urls(count: int = 12) -> list[str]:
    """
    A fixed sample of URL shapes the service accepts, drawn from the cross
    product of the parts the guard parses: leading whitespace, scheme case,
    host kind, port and path prefix. Seeded, so a failure reproduces.
    """
    shapes = itertools.product(
        ["", " ", "\u00a0", "\t"],
        ["http", "https", "HTTP", "Https"],
        ["rabbitmq", "broker.example.com", "10.0.0.5", "[::1]", "[fd00::5]"],
        ["", ":15672", ":443"],
        ["", "/", "/rabbitmq", "/a/b/", "/x@y"],
    )
    urls = [
        f"{lead}{scheme}://{host}{port}{path}"
        for lead, scheme, host, port, path in shapes
    ]
    return random.Random(7105).sample(urls, count)


class TestManagementUrlShape:
    """
    The render guard refuses the URL shapes the service would refuse at
    startup, so a bad URL fails `helm upgrade` instead of crash-looping the
    pods -- and it never refuses one the service accepts.
    """

    @pytest.mark.parametrize("url", ACCEPTED_URLS)
    def test_the_service_accepts_it(self, url):
        # Guards the render test below: a URL the service refused would make
        # "the chart renders it" prove nothing about the two agreeing.
        assert _service_refusal(url) is None

    @pytest.mark.parametrize("url", ACCEPTED_URLS)
    def test_renders(self, url):
        result = _render_with_url(url)

        assert result.returncode == 0, result.stderr

    def test_a_non_numeric_port_renders(self):
        # Left to the service, which the next test pins.
        result = _render_with_url(SERVICE_ONLY_REJECTED_URL)

        assert result.returncode == 0, result.stderr

    def test_a_non_numeric_port_is_refused_by_the_service_at_startup(self):
        refusal = _service_refusal(SERVICE_ONLY_REJECTED_URL)

        assert "OMNI_EVENTS_RABBITMQ_MANAGEMENT_URL is not a valid URL" in (
            refusal or ""
        )

    @pytest.mark.parametrize("url, reason", REJECTED_URLS)
    def test_the_service_refuses_it(self, url, reason):
        # Guards the render tests below: the chart refusing a URL the service
        # would accept is the one disagreement that must not exist.
        assert _service_refusal(url) is not None

    @pytest.mark.parametrize("url, reason", REJECTED_URLS)
    def test_fails_the_render_with_the_reason(self, url, reason):
        error = _render_error(_render_with_url(url))

        assert f"rabbitmq.managementApi.baseUrl {reason}" in error

    @pytest.mark.parametrize("url, reason", REJECTED_URLS)
    def test_the_failure_never_echoes_the_url(self, url, reason):
        # An operator may have written credentials into the URL.
        error = _render_error(_render_with_url(url))

        assert "leaky" not in error

    def test_a_fallback_url_names_the_key_that_supplied_it(self):
        # The URL came from the policy hook's value, so that is the key the
        # operator has to fix.
        error = _render_error(
            _render_with_url(
                "ftp://leaky-host",
                "rabbitmq.managementApi.baseUrl=",
                key="policyHook.managementApi.baseUrl",
            )
        )

        assert "policyHook.managementApi.baseUrl must be an http or https URL" in error

    @pytest.mark.parametrize("url", _sampled_accepted_urls())
    def test_a_url_the_service_accepts_renders(self, url):
        assert _service_refusal(url) is None
        result = _render_with_url(url)

        assert result.returncode == 0, result.stderr


class TestCheckedInValuesFiles:
    """
    The values files that render the chart outside these tests render: Checkov
    passes a chart it cannot render with only a warning, and `/deploy-local`
    installs with the local overlay. The Checkov values turn the switch on, so
    the scanned render carries the credential rows; the local values leave it
    at its default, so a local install needs no management credential.
    """

    def test_the_checkov_values_render(self):
        assert _render_with_values_file(CHECKOV_VALUES).returncode == 0

    def test_the_checkov_values_fall_back_to_the_hooks_url(self):
        checkov = yaml.safe_load(CHECKOV_VALUES.read_text())
        hook_url = checkov["policyHook"]["managementApi"]["baseUrl"]

        data = _settings_data(_stdout(_render_with_values_file(CHECKOV_VALUES)))

        assert data[URL_ENV] == hook_url

    @pytest.mark.parametrize("env_name", [USERNAME_ENV, PASSWORD_ENV])
    def test_the_checkov_values_render_the_credential_rows(self, env_name):
        deployment = _service_deployment(
            _stdout(_render_with_values_file(CHECKOV_VALUES))
        )

        assert env_name in _env_names(deployment)

    def test_the_local_values_render(self):
        assert _render_with_values_file(LOCAL_VALUES).returncode == 0

    def test_the_local_values_leave_the_switch_off(self):
        data = _settings_data(_stdout(_render_with_values_file(LOCAL_VALUES)))

        assert (data[ENABLED_ENV], URL_ENV in data) == ("false", False)
