# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The chart's `observability` block, forward direction, and its render rules.

The guard is the table OBSERVABILITY_VALUES: one row per value under
`observability` in values.yaml, each naming every DESTINATION the value
reaches. A destination is a pod surface (the settings ConfigMap, which feeds
the service pods, or the explicit env of the autoscaler or the queue-policy
hook Job's container), the env var rendered there, and the settings class and
field that read it in that pod. The table is checked against both ends:

* the values file: the table's paths are exactly the block's leaves, so a value
  with no row, such as a re-added `endpoint.http`, fails
  (TestEveryObservabilityValueHasARow);
* the template: each row's two samples render, at every destination, to the
  sample's text (TestObservabilityValueRendersAtEveryDestination), so a row
  rendered as a literal, or wired to the wrong values key, fails;
* the settings: each destination's render, made the process environment,
  loads into its class as the sample's value
  (TestObservabilityValueLoadsAtEveryDestination), so a format mismatch fails.

The reverse direction, that every declared setting reaches the chart or is
recorded as fixed, is test_settings_surface_closure.py, which also checks the
CommonSettings fields the autoscaler and the hook Job read
(AUTOSCALER_COMMON_READS). The rename direction, that every rendered
OMNI_EVENTS_ name is a declared field, is test_stream_cap_settings_template.py.

RESOLVING A FAILURE: a new value under `observability` needs a row here naming
every pod it reaches, and a row needs a rendered env var that a settings class
of that pod declares.

Six sibling modules pin the render rules around the table, through the shared
helpers in observability_render.py:

* test_observability_signals.py: which rows each signal combination renders,
  the deprecated `telemetry` block's precedence, the absence of any logs
  endpoint, and the refusal of an enabled signal with no endpoint;
* test_observability_defaults.py: nil-safety, the service name's fallback, the
  shape of the explicit pod entries, the structured-logging default, and the
  autoscaler's lack of tracing rows;
* test_observability_sampling_ratio.py: the sampling ratio's grammar (a number
  from 0 to 1 that a float64 represents);
* test_observability_headers.py: the access-record rows with their header-map
  refusals, and the forwarded-headers row with its list refusals;
* test_observability_operations.py: the access-record operation-filter rows,
  their refusals, and the chart's copy of the published operation names;
* test_observability_switches.py: the tracing, metrics, access-records and
  structured-logging switches, read as the service reads a bool (an empty one
  as false, any other unreadable one refused).
"""

import shutil
from typing import NamedTuple

import pytest
import yaml
from notification_common.config.common_settings import CommonSettings
from notification_common.scaler.scaler_settings import ScalerSettings

from app.config.settings import Settings
from tests.helm.conftest import (
    METRICS_ENDPOINT,
    METRICS_ON,
    TRACING_ENDPOINT,
    TRACING_ON,
    use_as_environment,
)
from tests.helm.observability_render import (
    ACCESS_LOGS_ON,
    AUTOSCALER,
    CHART_PATH,
    CONFIGMAP,
    ENV_ACCESS_LOG_ENABLED,
    ENV_ACCESS_LOG_EXCLUDE_OPERATIONS,
    ENV_ACCESS_LOG_HEADERS,
    ENV_ACCESS_LOG_INCLUDE_OPERATIONS,
    ENV_FORWARD_HEADERS,
    ENV_LOG_LEVEL,
    ENV_METRICS_ENABLED,
    ENV_METRICS_ENDPOINT,
    ENV_SCALER_LOG_LEVEL,
    ENV_SERVICE_NAME,
    ENV_STRUCTURED_LOGGING,
    ENV_TRACE_SAMPLING_RATIO,
    ENV_TRACING_ENABLED,
    ENV_TRACING_ENDPOINT,
    HOOK_JOB,
    surface_env,
)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


class Sample(NamedTuple):
    """
    One value set for a row: as `--set` spells it (`--set-json` when
    ``as_json``, for a map), rendered, and loaded.
    """

    value: str
    rendered: str
    loaded: object
    as_json: bool = False


class Destination(NamedTuple):
    """Where a value lands: the surface, its env var, and the field reading it."""

    surface: str
    env: str
    settings_cls: type
    field: str


class ObservabilityValue(NamedTuple):
    """
    One value under `observability` and every destination it reaches.

    `condition` holds the `--set` values that make the row render. The two
    samples differ from each other and from the default, so a row rendered as
    a literal, or wired to another values key, fails one of them.
    """

    path: str
    destinations: tuple[Destination, ...]
    condition: tuple[str, ...]
    samples: tuple[Sample, Sample]


def _verbatim(value: str) -> Sample:
    """A string sample that renders and loads exactly as it was set."""
    return Sample(value, value, value)


BOOLEAN_SAMPLES = (Sample("true", "true", True), Sample("false", "false", False))


def _common(surface: str, env: str, field: str) -> Destination:
    """A destination read by the pod's CommonSettings."""
    return Destination(surface, env, CommonSettings, field)


# An operation list: comma-separated, which the service splits back into the
# list; a row rendered in another form (such as a JSON array) fails the load.
# Published names, so the render passes its check while records are on.
_OPERATION_SAMPLES = (
    Sample(
        '["create_durable_queue"]',
        "create_durable_queue",
        ["create_durable_queue"],
        as_json=True,
    ),
    Sample(
        '["update_durable_queue", "delete_durable_queue"]',
        "update_durable_queue,delete_durable_queue",
        ["update_durable_queue", "delete_durable_queue"],
        as_json=True,
    ),
)

OBSERVABILITY_VALUES = [
    ObservabilityValue(
        path="headers.forward",
        destinations=(
            Destination(CONFIGMAP, ENV_FORWARD_HEADERS, Settings, "forward_headers"),
        ),
        condition=(),
        # Comma-separated, which the service splits back into the list and
        # lower-cases; a row rendered in another form (such as a JSON array)
        # fails the load, because the service does not parse JSON here.
        samples=(
            Sample('["X-Request-Id"]', "X-Request-Id", ["x-request-id"], as_json=True),
            Sample(
                '["x-request-id", "x-correlation-id"]',
                "x-request-id,x-correlation-id",
                ["x-request-id", "x-correlation-id"],
                as_json=True,
            ),
        ),
    ),
    ObservabilityValue(
        path="logging.access.enabled",
        destinations=(
            Destination(
                CONFIGMAP, ENV_ACCESS_LOG_ENABLED, Settings, "access_log_enabled"
            ),
        ),
        condition=(),
        samples=BOOLEAN_SAMPLES,
    ),
    ObservabilityValue(
        path="logging.access.headers",
        destinations=(
            Destination(
                CONFIGMAP, ENV_ACCESS_LOG_HEADERS, Settings, "access_log_headers"
            ),
        ),
        condition=ACCESS_LOGS_ON,
        # A JSON object, which the service parses back to the same map; a
        # row rendered in another form (such as CSV) fails the load.
        samples=(
            Sample(
                '{"ua": "user-agent"}',
                '{"ua":"user-agent"}',
                {"ua": "user-agent"},
                as_json=True,
            ),
            Sample(
                '{"ip": "x-forwarded-for", "ua": "user-agent"}',
                '{"ip":"x-forwarded-for","ua":"user-agent"}',
                {"ip": "x-forwarded-for", "ua": "user-agent"},
                as_json=True,
            ),
        ),
    ),
    ObservabilityValue(
        path="logging.access.operations.include",
        destinations=(
            Destination(
                CONFIGMAP,
                ENV_ACCESS_LOG_INCLUDE_OPERATIONS,
                Settings,
                "access_log_include_operations",
            ),
        ),
        condition=ACCESS_LOGS_ON,
        samples=_OPERATION_SAMPLES,
    ),
    ObservabilityValue(
        path="logging.access.operations.exclude",
        destinations=(
            Destination(
                CONFIGMAP,
                ENV_ACCESS_LOG_EXCLUDE_OPERATIONS,
                Settings,
                "access_log_exclude_operations",
            ),
        ),
        condition=ACCESS_LOGS_ON,
        samples=_OPERATION_SAMPLES,
    ),
    ObservabilityValue(
        path="logging.level",
        destinations=(
            Destination(CONFIGMAP, ENV_LOG_LEVEL, Settings, "log_level"),
            Destination(
                AUTOSCALER, ENV_SCALER_LOG_LEVEL, ScalerSettings, "scaler_log_level"
            ),
        ),
        condition=(),
        samples=(_verbatim("DEBUG"), _verbatim("ERROR")),
    ),
    ObservabilityValue(
        path="logging.structured.enabled",
        destinations=(
            Destination(
                CONFIGMAP, ENV_STRUCTURED_LOGGING, Settings, "structured_logging"
            ),
            _common(AUTOSCALER, ENV_STRUCTURED_LOGGING, "structured_logging"),
            _common(HOOK_JOB, ENV_STRUCTURED_LOGGING, "structured_logging"),
        ),
        condition=(),
        samples=BOOLEAN_SAMPLES,
    ),
    ObservabilityValue(
        path="serviceName",
        destinations=(
            Destination(CONFIGMAP, ENV_SERVICE_NAME, Settings, "service_name"),
            _common(AUTOSCALER, ENV_SERVICE_NAME, "service_name"),
            _common(HOOK_JOB, ENV_SERVICE_NAME, "service_name"),
        ),
        condition=(),
        samples=(_verbatim("service-name-a"), _verbatim("service-name-b")),
    ),
    ObservabilityValue(
        path="tracing.enabled",
        destinations=(
            Destination(CONFIGMAP, ENV_TRACING_ENABLED, Settings, "tracing_enabled"),
        ),
        # Metrics on keeps the flag rows rendered when tracing is off, and the
        # tracing endpoint lets the render succeed when tracing is on.
        condition=(
            *METRICS_ON,
            f"observability.tracing.endpoint.grpc={TRACING_ENDPOINT}",
        ),
        samples=BOOLEAN_SAMPLES,
    ),
    ObservabilityValue(
        path="tracing.endpoint.grpc",
        destinations=(
            Destination(
                CONFIGMAP, ENV_TRACING_ENDPOINT, Settings, "otlp_tracing_endpoint"
            ),
        ),
        condition=("observability.tracing.enabled=true",),
        samples=(
            _verbatim("http://tracing-a:4317"),
            _verbatim("http://tracing-b:4317"),
        ),
    ),
    ObservabilityValue(
        path="tracing.samplingRatio",
        destinations=(
            Destination(
                CONFIGMAP, ENV_TRACE_SAMPLING_RATIO, Settings, "trace_sampling_ratio"
            ),
        ),
        condition=TRACING_ON,
        samples=(Sample("0.25", "0.25", 0.25), Sample("0.5", "0.5", 0.5)),
    ),
    ObservabilityValue(
        path="metrics.enabled",
        destinations=(
            Destination(CONFIGMAP, ENV_METRICS_ENABLED, Settings, "metrics_enabled"),
        ),
        condition=(
            *TRACING_ON,
            f"observability.metrics.endpoint.grpc={METRICS_ENDPOINT}",
        ),
        samples=BOOLEAN_SAMPLES,
    ),
    ObservabilityValue(
        path="metrics.endpoint.grpc",
        destinations=(
            Destination(
                CONFIGMAP, ENV_METRICS_ENDPOINT, Settings, "otlp_metrics_endpoint"
            ),
        ),
        condition=("observability.metrics.enabled=true",),
        samples=(
            _verbatim("http://metrics-a:4317"),
            _verbatim("http://metrics-b:4317"),
        ),
    ),
]

ROW_DESTINATION_SAMPLES = [
    pytest.param(
        row,
        destination,
        sample,
        id=f"{row.path}@{destination.surface}={sample.value}",
    )
    for row in OBSERVABILITY_VALUES
    for destination in row.destinations
    for sample in row.samples
]


def _sample_env(row: ObservabilityValue, sample: Sample, surface: str):
    """The env ``surface`` renders with ``row`` set to ``sample``."""
    setting = f"observability.{row.path}={sample.value}"
    if sample.as_json:
        return surface_env(row.condition, set_json=(setting,))[surface]
    return surface_env((*row.condition, setting))[surface]


def _leaves(mapping: dict, prefix: str = "") -> set[str]:
    """
    The dotted paths of the leaves under ``mapping``. A non-empty map is
    descended into; anything else, an empty map or a list included, is a leaf.
    """
    leaves = set()
    for key, value in mapping.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            leaves |= _leaves(value, f"{path}.")
        else:
            leaves.add(path)
    return leaves


def _chart_observability_values() -> dict:
    with open(CHART_PATH / "values.yaml") as values_file:
        return yaml.safe_load(values_file)["observability"]


class TestEveryObservabilityValueHasARow:
    """The table's paths are exactly the leaves under `observability`."""

    def test_the_table_matches_the_values_file(self):
        assert {row.path for row in OBSERVABILITY_VALUES} == _leaves(
            _chart_observability_values()
        )

    def test_an_unrowed_value_is_found(self):
        # The check above, shown to fail on a re-added dead key.
        values = _chart_observability_values()
        values["tracing"]["endpoint"]["http"] = ""

        unrowed = _leaves(values) - {row.path for row in OBSERVABILITY_VALUES}

        assert unrowed == {"tracing.endpoint.http"}

    def test_an_empty_map_is_a_leaf(self):
        assert _leaves({"access": {"headers": {}}}) == {"access.headers"}

    def test_a_list_is_a_leaf(self):
        assert _leaves({"headers": {"forward": []}}) == {"headers.forward"}

    @pytest.mark.parametrize("row", OBSERVABILITY_VALUES, ids=lambda row: row.path)
    def test_the_two_samples_differ(self, row):
        assert row.samples[0].rendered != row.samples[1].rendered

    @pytest.mark.parametrize(
        "row, destination",
        [
            pytest.param(row, d, id=f"{row.path}@{d.surface}")
            for row in OBSERVABILITY_VALUES
            for d in row.destinations
        ],
    )
    def test_each_destination_names_a_declared_field(self, row, destination):
        assert destination.field in destination.settings_cls.model_fields


class TestObservabilityValueRendersAtEveryDestination:
    """Each sample renders, at every destination of its row, to its text."""

    @pytest.mark.parametrize("row, destination, sample", ROW_DESTINATION_SAMPLES)
    def test_the_sample_renders(self, row, destination, sample):
        env = _sample_env(row, sample, destination.surface)

        assert env[destination.env] == sample.rendered


@pytest.mark.parametrize("row, destination, sample", ROW_DESTINATION_SAMPLES)
class TestObservabilityValueLoadsAtEveryDestination:
    """
    Each destination's render, made the process environment, loads into the
    pod's settings class as the sample's value: the round trip catches a
    format the class parses differently from how the chart renders it.
    """

    def test_the_sample_loads(self, monkeypatch, row, destination, sample):
        use_as_environment(monkeypatch, _sample_env(row, sample, destination.surface))

        loaded = getattr(destination.settings_cls(), destination.field)

        assert loaded == sample.loaded
