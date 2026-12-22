# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Helm-template pins for how integer settings render (the integer helper).

Helm reads a values file through JSON, so every number in one arrives as a
float64, and a template prints a float64 of 1,000,000 or more in exponent form
("1e+06"). pydantic refuses that text for an `int` field, so before the
`event-consumer-service.integer` helper a values file that set an integer
setting to a million or more crash-looped the pod -- and the dead-letter queue
rows could not ship at all, because their defaults (1000000 and 1209600000)
are past that point.

The helper prints an integral float64 below 2^53 as plain digits and every
other value exactly as the template would without it, so a value the setting
cannot take still reaches pydantic and fails loudly at startup instead of
being coerced into one the operator did not write.

The overrides here go through `--set-json` (the float64 shape a values file
produces) wherever the float64 path is under test: `--set` delivers an integer
as an int64, which never printed in exponent form, so it cannot reproduce the
bug.

INTEGER_ROWS lists every row that renders an integer setting, and each is
rendered from a values-file 2000000. A completeness check ties the table to
the render: every rendered key whose field is `int` or `int | None` must be in
it, so a new integer row cannot skip the helper unnoticed.
"""

import shutil
import subprocess
from pathlib import Path
from typing import get_args

import pytest
import yaml
from notification_common.config.auth_settings import AuthSettings
from notification_common.scaler.scaler_settings import ScalerSettings

from app.config.settings import Settings
from tests.helm.conftest import disable_policy_hook, setting_field_name

CHART_PATH = Path(__file__).resolve().parents[2] / "helm" / "event-consumer-service"

SETTINGS_CONFIGMAP_TEMPLATE = "templates/settings-configmap.yaml"
AUTOSCALER_TEMPLATE = "templates/autoscaler-deployment.yaml"

ENV_DLQ_MESSAGE_TTL = "OMNI_EVENTS_DEAD_LETTER_QUEUE_MESSAGE_TTL_MS"
ENV_DLQ_MAX_LENGTH = "OMNI_EVENTS_DEAD_LETTER_QUEUE_MAX_LENGTH"
ENV_CHANNEL_WAIT = "OMNI_EVENTS_RABBITMQ_CHANNEL_WAIT_MS"

VALUES_DLQ_MAX_LENGTH = "rabbitmq.dead_letter_queue_max_length"
VALUES_CHANNEL_WAIT = "rabbitmq.channel_wait_ms"

# Past the 1e6 point where a float64 prints in exponent form ("2e+06").
TWO_MILLION = "2000000"

# The dead-letter queue defaults, both past the 1e6 point where a float64
# prints in exponent form.
DEFAULT_DLQ_MESSAGE_TTL = "1209600000"
DEFAULT_DLQ_MAX_LENGTH = "1000000"

# 2^53 + 1: the smallest integer a float64 cannot hold. As an int64 from
# `--set` it must print exactly; any path through float64 would print
# 9007199254740992.
INT64_BEYOND_FLOAT_PRECISION = "9007199254740993"

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


def _render(*extra_set: tuple[str, str], show_only: str) -> str:
    """Run `helm template` with (flag, key=value) overrides; fail on error."""
    args = ["helm", "template", "ec", str(CHART_PATH), "--namespace", "storage-api"]
    args.extend(["--show-only", show_only])
    # Before the caller's own overrides: helm takes the last --set, so an
    # explicit policyHook setting in extra_set still wins.
    disable_policy_hook(args)
    for flag, kv in extra_set:
        args.extend([flag, kv])
    result = subprocess.run(args, capture_output=True, text=True)
    assert result.returncode == 0, (
        f"helm template failed:\nstdout:\n{result.stdout}\n" f"stderr:\n{result.stderr}"
    )
    return result.stdout


def _only_document(out: str) -> dict:
    docs = [d for d in yaml.safe_load_all(out) if d]
    assert len(docs) == 1, f"expected exactly one document, got {len(docs)}:\n{out}"
    return docs[0]


def _settings_data(*extra_set: tuple[str, str]) -> dict[str, str]:
    """The settings ConfigMap's `data`, parsed structurally."""
    return _only_document(_render(*extra_set, show_only=SETTINGS_CONFIGMAP_TEMPLATE))[
        "data"
    ]


def _autoscaler_env(*extra_set: tuple[str, str]) -> dict[str, str]:
    """The autoscaler container's env as {name: value}, `valueFrom` skipped."""
    doc = _only_document(_render(*extra_set, show_only=AUTOSCALER_TEMPLATE))
    container = doc["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e["value"] for e in container["env"] if "value" in e}


@pytest.fixture(scope="module")
def default_data() -> dict[str, str]:
    """The settings ConfigMap data of a stock render. Read-only; shared."""
    return _settings_data()


class TestDeadLetterQueueDefaultsRenderAsDigits:
    """The DLQ defaults come from values.yaml as float64s and must print whole."""

    def test_message_ttl_default_renders_as_digits(self, default_data):
        assert default_data[ENV_DLQ_MESSAGE_TTL] == DEFAULT_DLQ_MESSAGE_TTL

    def test_max_length_default_renders_as_digits(self, default_data):
        assert default_data[ENV_DLQ_MAX_LENGTH] == DEFAULT_DLQ_MAX_LENGTH


def _rendered_value(template: str, env: str, *extra_set: tuple[str, str]) -> str:
    """The value one row of `template` renders for `env`."""
    if template == SETTINGS_CONFIGMAP_TEMPLATE:
        return _settings_data(*extra_set)[env]
    return _autoscaler_env(*extra_set)[env]


def _integer_row(
    template: str, env: str, values_key: str, *extra_set: str, id_suffix: str = ""
):
    """One INTEGER_ROWS entry; `extra_set` holds `--set` pairs the row needs."""
    surface = "configmap" if template == SETTINGS_CONFIGMAP_TEMPLATE else "autoscaler"
    return pytest.param(
        template,
        env,
        values_key,
        tuple(("--set", kv) for kv in extra_set),
        id=f"{surface}-{setting_field_name(env)}{id_suffix}",
    )


# Every row that renders an `int` or `int | None` setting, which is every row
# that must call the integer helper: (template, env var, values key, extra
# overrides). The ConfigMap's SCALER_MAX_REPLICAS row has two branches, so it
# appears twice, once with autoscaling off.
INTEGER_ROWS = [
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_GRPC_KEEPALIVE_TIME_MS",
        "service.grpc.keepaliveTimeMs",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_GRPC_KEEPALIVE_TIMEOUT_MS",
        "service.grpc.keepaliveTimeoutMs",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_PERMISSIONS_TTL_SECONDS",
        "permissions.ttl_seconds",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE, "OMNI_EVENTS_REST_PORT", "service.rest.port"
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_UNAUTHORIZED_RECHECK_SECONDS",
        "permissions.storage_permissions.unauthorized_recheck_seconds",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_PREVIOUSLY_VISIBLE_PATHS_TTL_SECONDS",
        "permissions.storage_permissions.previously_visible_paths_ttl_seconds",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE, "OMNI_EVENTS_AUTH_CONTEXT_TTL", "authContextTtl"
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_RABBITMQ_CHANNEL_CLIENT_LIMIT",
        "rabbitmq.channel_client_limit",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_RABBITMQ_CHANNEL_POOL_SIZE",
        "rabbitmq.channel_pool_size",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_RABBITMQ_CHANNEL_POOL_MIN_SIZE",
        "rabbitmq.channel_pool_min_size",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_RABBITMQ_CHANNEL_WAIT_MS",
        "rabbitmq.channel_wait_ms",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_NON_DURABLE_QUEUE_TTL_SECONDS",
        "rabbitmq.non_durable_queue_ttl_seconds",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_READINESS_MIN_AVAILABLE_CHANNELS",
        "rabbitmq.readiness_min_available_channels",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_RABBITMQ_CHANNEL_PREFETCH_COUNT",
        "rabbitmq.channel_prefetch_count",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_BROKER_STREAM_MEMORY_BUDGET_MIB",
        "rabbitmq.broker_stream_memory_budget_mib",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_MAX_NON_DURABLE_STREAMS_PER_POD",
        "rabbitmq.max_non_durable_streams_per_pod",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_SCALER_MAX_REPLICAS",
        "channelPoolAutoscaling.maxReplicas",
        id_suffix="-autoscaling-on",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_SCALER_MAX_REPLICAS",
        "replicaCount",
        "channelPoolAutoscaling.enabled=false",
        id_suffix="-autoscaling-off",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_MAX_RE_ROUTABLE_STREAMS_PER_POD",
        "rabbitmq.max_re_routable_streams_per_pod",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_DURABLE_CONSUMER_PREFETCH_COUNT",
        "rabbitmq.durable_consumer_prefetch_count",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_DEAD_LETTER_BROWSE_PREFETCH_COUNT",
        "rabbitmq.dead_letter_browse_prefetch_count",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_RABBITMQ_DURABLE_CHANNEL_POOL_SIZE",
        "rabbitmq.durable_channel_pool_size",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_RABBITMQ_DURABLE_CHANNEL_POOL_MIN_SIZE",
        "rabbitmq.durable_channel_pool_min_size",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_RABBITMQ_DURABLE_CHANNEL_PREFETCH_COUNT",
        "rabbitmq.durable_channel_prefetch_count",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_RABBITMQ_DURABLE_CHANNEL_WAIT_MS",
        "rabbitmq.durable_channel_wait_ms",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_RABBITMQ_DURABLE_CHANNEL_CLIENT_LIMIT",
        "rabbitmq.durable_channel_client_limit",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_DEAD_LETTER_QUEUE_MESSAGE_TTL_MS",
        "rabbitmq.dead_letter_queue_message_ttl_ms",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_DEAD_LETTER_QUEUE_MAX_LENGTH",
        "rabbitmq.dead_letter_queue_max_length",
    ),
    _integer_row(
        SETTINGS_CONFIGMAP_TEMPLATE,
        "OMNI_EVENTS_CACHE_WRITER_BUFFER_CAP",
        "redis.cache_writer_buffer_cap",
    ),
    _integer_row(
        AUTOSCALER_TEMPLATE, "OMNI_EVENTS_SCALER_METRICS_PORT", "service.rest.port"
    ),
    _integer_row(
        AUTOSCALER_TEMPLATE,
        "OMNI_EVENTS_SCALER_MIN_AVAILABLE_CAPACITY",
        "channelPoolAutoscaling.minAvailableCapacity",
    ),
    _integer_row(
        AUTOSCALER_TEMPLATE,
        "OMNI_EVENTS_SCALER_MIN_REPLICAS",
        "channelPoolAutoscaling.minReplicas",
    ),
    _integer_row(
        AUTOSCALER_TEMPLATE,
        "OMNI_EVENTS_SCALER_MAX_REPLICAS",
        "channelPoolAutoscaling.maxReplicas",
    ),
    _integer_row(
        AUTOSCALER_TEMPLATE,
        "OMNI_EVENTS_SCALER_SCALE_UP_COOLDOWN_SECONDS",
        "channelPoolAutoscaling.scaleUpCooldownSeconds",
    ),
    _integer_row(
        AUTOSCALER_TEMPLATE,
        "OMNI_EVENTS_SCALER_SCALE_DOWN_COOLDOWN_SECONDS",
        "channelPoolAutoscaling.scaleDownCooldownSeconds",
    ),
    _integer_row(
        AUTOSCALER_TEMPLATE,
        "OMNI_EVENTS_SCALER_SCALE_DOWN_WINDOW_SECONDS",
        "channelPoolAutoscaling.scaleDownWindowSeconds",
    ),
    _integer_row(
        AUTOSCALER_TEMPLATE,
        "OMNI_EVENTS_SCALER_POST_SCALE_UP_STABILIZATION_SECONDS",
        "channelPoolAutoscaling.postScaleUpStabilizationSeconds",
    ),
]

# The settings classes that read each template's rows: the service pod reads
# the ConfigMap through Settings and AuthSettings, the autoscaler pod reads its
# env through ScalerSettings.
READERS = {
    SETTINGS_CONFIGMAP_TEMPLATE: (Settings, AuthSettings),
    AUTOSCALER_TEMPLATE: (ScalerSettings,),
}

# Renders whose union holds every row: the default render, plus the overrides
# that make the two optional stream-cap rows appear and the observability
# branch of the ConfigMap's first block.
KEY_SET_RENDERS = [
    (),
    (
        ("--set", "rabbitmq.max_non_durable_streams_per_pod=333"),
        ("--set", "rabbitmq.max_re_routable_streams_per_pod=250"),
    ),
    (
        ("--set", "observability.metrics.enabled=true"),
        ("--set", "observability.metrics.endpoint.grpc=collector.example.com:4317"),
        ("--set", "observability.tracing.enabled=true"),
        ("--set", "observability.tracing.endpoint.grpc=collector.example.com:4317"),
    ),
]


def _is_integer(annotation) -> bool:
    """Whether a field annotation is `int` or `int | None`."""
    return annotation is int or set(get_args(annotation)) == {int, type(None)}


def _integer_keys(template: str, env_names: set[str]) -> set[tuple[str, str]]:
    """The (template, env var) pairs among `env_names` that set an integer."""
    keys = set()
    for name in env_names:
        field = setting_field_name(name)
        for settings_cls in READERS[template]:
            info = settings_cls.model_fields.get(field)
            if info is not None and _is_integer(info.annotation):
                keys.add((template, name))
    return keys


@pytest.fixture(scope="module")
def rendered_integer_keys() -> set[tuple[str, str]]:
    """Every (template, env var) pair rendered that sets an integer setting."""
    keys = set()
    for extra_set in KEY_SET_RENDERS:
        keys |= _integer_keys(
            SETTINGS_CONFIGMAP_TEMPLATE, set(_settings_data(*extra_set))
        )
        keys |= _integer_keys(AUTOSCALER_TEMPLATE, set(_autoscaler_env(*extra_set)))
    return keys


def _table_keys() -> set[tuple[str, str]]:
    return {(row.values[0], row.values[1]) for row in INTEGER_ROWS}


class TestEveryIntegerRowRendersDigits:
    """Each integer row prints a values-file 2000000 as plain digits.

    One render per row, so no other row's value or guard is in play. A row
    that prints the value without the integer helper renders "2e+06", which
    pydantic refuses for an int field. The other helm tests mostly override
    with `--set`, whose int64 never prints in exponent form, so for most rows
    this is the only test that sees the row lose the helper.
    """

    @pytest.mark.parametrize("template, env, values_key, extra_set", INTEGER_ROWS)
    def test_row_renders_digits(self, template, env, values_key, extra_set):
        rendered = _rendered_value(
            template, env, *extra_set, ("--set-json", f"{values_key}={TWO_MILLION}")
        )

        assert rendered == TWO_MILLION


class TestIntegerRowTableIsComplete:
    """INTEGER_ROWS lists exactly the rendered rows that set an integer.

    "A new integer row must call the helper" is otherwise only a template
    comment: a row missing from the table is never rendered from a float64.
    """

    def test_every_rendered_integer_row_is_in_the_table(self, rendered_integer_keys):
        missing = sorted(rendered_integer_keys - _table_keys())

        assert missing == [], (
            f"integer rows missing from INTEGER_ROWS: {missing}. Render each "
            "through the event-consumer-service.integer helper and add it."
        )

    def test_every_table_row_is_a_rendered_integer_row(self, rendered_integer_keys):
        stale = sorted(_table_keys() - rendered_integer_keys)

        assert stale == [], f"INTEGER_ROWS entries that are not rendered: {stale}"


class TestNegativeValuesFileIntegerRendersAsDigits:
    """The helper covers the negative half of the exact range too."""

    def test_a_negative_integer_renders_digits(self):
        # So a negative value reaches pydantic as an integer it can refuse by
        # its bound, not as exponent text.
        data = _settings_data(("--set-json", f"{VALUES_DLQ_MAX_LENGTH}=-2000000"))

        assert data[ENV_DLQ_MAX_LENGTH] == "-2000000"


class TestValuesTheHelperLeavesUnchanged:
    """Every value the helper cannot print exactly as an integer passes through.

    Each would otherwise be coerced into a number the operator did not write
    and that pydantic would then accept: Helm's `int` truncates 15.5 to 15,
    maps an unparseable string to 0, maps null to 0, and wraps 2^63 or more.
    """

    def test_a_non_integral_float_is_not_truncated(self):
        data = _settings_data(("--set-json", f"{VALUES_CHANNEL_WAIT}=15.5"))

        assert data[ENV_CHANNEL_WAIT] == "15.5"

    def test_a_non_numeric_string_is_not_coerced_to_zero(self):
        data = _settings_data(("--set-string", f"{VALUES_CHANNEL_WAIT}=abc"))

        assert data[ENV_CHANNEL_WAIT] == "abc"

    def test_null_renders_empty_rather_than_zero(self):
        data = _settings_data(("--set", f"{VALUES_DLQ_MAX_LENGTH}=null"))

        assert data[ENV_DLQ_MAX_LENGTH] == ""

    def test_an_int64_from_set_renders_unchanged(self):
        # Exact even past float64's precision, so the int64 never went
        # through float64.
        data = _settings_data(
            ("--set", f"{VALUES_DLQ_MAX_LENGTH}={INT64_BEYOND_FLOAT_PRECISION}")
        )

        assert data[ENV_DLQ_MAX_LENGTH] == INT64_BEYOND_FLOAT_PRECISION

    def test_a_float_beyond_exact_range_is_not_wrapped(self):
        # 1e20 is past 2^63, where int64 conversion wraps to a negative number.
        # Left in exponent form, pydantic refuses it at startup instead.
        data = _settings_data(("--set-json", f"{VALUES_DLQ_MAX_LENGTH}=1e20"))

        assert data[ENV_DLQ_MAX_LENGTH] == "1e+20"
