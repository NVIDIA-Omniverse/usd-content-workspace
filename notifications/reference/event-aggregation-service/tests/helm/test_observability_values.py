# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The guard table of the chart's `observability` block.

The guard proper is the table `OBSERVABILITY_VALUES`, one row per value under
`observability` in values.yaml. Each row names the env var the value renders to
and the notification-common settings field that reads it, and the guard checks
the table against both ends:

* the values file: the table's paths are exactly the block's leaves, so a value
  with no row (dead config, such as the former `endpoint.http` fields) fails
  (TestEveryObservabilityValueHasARow);
* the template: each row's value renders to its own env var, in the form the
  service parses back to the same value (TestObservabilityValueRendersItsEnvVar,
  TestObservabilityValueLoadsIntoSettings);
* the settings model: every observability-family field is either some row's
  field or listed in `NOT_EXPOSED` with its reason, so a notification-common
  pin bump that adds an observability setting nobody classified fails
  (TestEveryObservabilitySettingIsClassified).

The all-on renders that the ConfigMap scans use, `ALL_SIGNALS_ON` and
`ALL_SIGNALS_ON_EXCLUDE` in conftest.py, must together set every value in the
table (TestAllSignalsOnSetsEveryValue), so a row whose ConfigMap row is
conditional is scanned with its condition met. They are two renders because
the operation filter's include and exclude lists cannot be set together.

RESOLVING A FAILURE: a new value under `observability` needs a row here and a
setting in `ALL_SIGNALS_ON` (or, for the exclude list's counterpart,
`ALL_SIGNALS_ON_EXCLUDE`), and a row needs a ConfigMap row in
templates/settings-configmap.yaml that names a field notification-common
declares. A new observability setting in the library needs a values key, a
ConfigMap row and a row here, or an entry in `NOT_EXPOSED` with the reason it
stays at the library default.

The rendering rules around the table are pinned in the sibling modules
test_observability_signals.py, test_observability_defaults.py,
test_observability_sampling_ratio.py, test_observability_headers.py,
test_observability_operations.py and test_observability_switches.py.
"""

from typing import NamedTuple

import pytest

from app.config.settings import Settings
from tests.helm.conftest import (
    ACCESS_RECORDS_ON,
    ALL_SIGNALS_ON,
    ALL_SIGNALS_ON_EXCLUDE,
    BATCH_PUBLISH_EVENTS,
    CHART_VALUES,
    ENV_ACCESS_LOG_ENABLED,
    ENV_ACCESS_LOG_EXCLUDE_OPERATIONS,
    ENV_ACCESS_LOG_HEADERS,
    ENV_ACCESS_LOG_INCLUDE_OPERATIONS,
    ENV_FORWARD_HEADERS,
    ENV_METRICS_ENABLED,
    ENV_METRICS_ENDPOINT,
    ENV_PREFIX,
    ENV_SERVICE_NAME,
    ENV_STRUCTURED_LOGGING,
    ENV_TRACE_SAMPLING_RATIO,
    ENV_TRACING_ENABLED,
    ENV_TRACING_ENDPOINT,
    METRICS_ENDPOINT,
    METRICS_ON,
    PUBLISH_EVENT,
    TRACING_ENDPOINT,
    TRACING_ON,
    apply_rendered_data,
    requires_helm,
    settings_data,
)


class Sample(NamedTuple):
    """One value set for a row, as `--set` spells it, rendered and loaded.

    `as_json` passes the value through `--set-json` instead, as a values file
    sets a map or a list.
    """

    value: str
    rendered: str
    loaded: object
    as_json: bool = False


class ObservabilityValue(NamedTuple):
    """One value under `observability`, and where it lands.

    `condition` holds the `--set` values that make the row render. Each row has
    two samples that differ from each other, so a row rendered as a literal, or
    wired to another values key, fails at least one of them.
    """

    path: str
    env: str
    field: str
    condition: tuple[str, ...]
    samples: tuple[Sample, Sample]


def _verbatim(value: str) -> Sample:
    """A string sample that renders and loads exactly as it was set."""
    return Sample(value, value, value)


def _sample_values(
    row: ObservabilityValue, sample: Sample
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The `--set` and the `--set-json` values that set `row` to `sample`."""
    setting = f"observability.{row.path}={sample.value}"
    if sample.as_json:
        return row.condition, (setting,)
    return (*row.condition, setting), ()


BOOLEAN_SAMPLES = (Sample("true", "true", True), Sample("false", "false", False))

OBSERVABILITY_VALUES = [
    ObservabilityValue(
        path="logging.level",
        env=f"{ENV_PREFIX}LOG_LEVEL",
        field="log_level",
        condition=(),
        samples=(_verbatim("DEBUG"), _verbatim("ERROR")),
    ),
    ObservabilityValue(
        path="logging.structured.enabled",
        env=ENV_STRUCTURED_LOGGING,
        field="structured_logging",
        condition=(),
        samples=BOOLEAN_SAMPLES,
    ),
    ObservabilityValue(
        path="logging.access.enabled",
        env=ENV_ACCESS_LOG_ENABLED,
        field="access_log_enabled",
        condition=(),
        samples=BOOLEAN_SAMPLES,
    ),
    ObservabilityValue(
        path="logging.access.headers",
        env=ENV_ACCESS_LOG_HEADERS,
        field="access_log_headers",
        condition=ACCESS_RECORDS_ON,
        # A JSON object, which the service parses back to the same map; a row
        # rendered in another form (such as CSV) fails the load.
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
    *(
        ObservabilityValue(
            path=f"logging.access.operations.{setting}",
            env=env,
            field=f"access_log_{setting}_operations",
            # Rendered whether access records are on or off, so the row needs
            # no condition.
            condition=(),
            # Comma-joined in list order, which the service splits back into
            # the list; a row rendered in another form (such as a JSON array)
            # fails the load, because the service does not parse JSON here.
            samples=(
                Sample(
                    f'["{PUBLISH_EVENT}"]', PUBLISH_EVENT, [PUBLISH_EVENT], as_json=True
                ),
                Sample(
                    f'["{BATCH_PUBLISH_EVENTS}", "{PUBLISH_EVENT}"]',
                    f"{BATCH_PUBLISH_EVENTS},{PUBLISH_EVENT}",
                    [BATCH_PUBLISH_EVENTS, PUBLISH_EVENT],
                    as_json=True,
                ),
            ),
        )
        for setting, env in (
            ("include", ENV_ACCESS_LOG_INCLUDE_OPERATIONS),
            ("exclude", ENV_ACCESS_LOG_EXCLUDE_OPERATIONS),
        )
    ),
    ObservabilityValue(
        path="serviceName",
        env=ENV_SERVICE_NAME,
        field="service_name",
        condition=(),
        samples=(_verbatim("service-name-a"), _verbatim("service-name-b")),
    ),
    ObservabilityValue(
        path="tracing.enabled",
        env=ENV_TRACING_ENABLED,
        field="tracing_enabled",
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
        env=ENV_TRACING_ENDPOINT,
        field="otlp_tracing_endpoint",
        condition=("observability.tracing.enabled=true",),
        samples=(
            _verbatim("http://tracing-a:4317"),
            _verbatim("http://tracing-b:4317"),
        ),
    ),
    ObservabilityValue(
        path="tracing.samplingRatio",
        env=ENV_TRACE_SAMPLING_RATIO,
        field="trace_sampling_ratio",
        condition=TRACING_ON,
        samples=(Sample("0.25", "0.25", 0.25), Sample("0.5", "0.5", 0.5)),
    ),
    ObservabilityValue(
        path="metrics.enabled",
        env=ENV_METRICS_ENABLED,
        field="metrics_enabled",
        condition=(
            *TRACING_ON,
            f"observability.metrics.endpoint.grpc={METRICS_ENDPOINT}",
        ),
        samples=BOOLEAN_SAMPLES,
    ),
    ObservabilityValue(
        path="metrics.endpoint.grpc",
        env=ENV_METRICS_ENDPOINT,
        field="otlp_metrics_endpoint",
        condition=("observability.metrics.enabled=true",),
        samples=(
            _verbatim("http://metrics-a:4317"),
            _verbatim("http://metrics-b:4317"),
        ),
    ),
    ObservabilityValue(
        path="headers.forward",
        env=ENV_FORWARD_HEADERS,
        field="forward_headers",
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
]

ROW_IDS = [row.path for row in OBSERVABILITY_VALUES]

ROW_SAMPLES = [
    pytest.param(row, sample, id=f"{row.path}={sample.value}")
    for row in OBSERVABILITY_VALUES
    for sample in row.samples
]

# The settings-field name prefixes of the observability family: the log level
# and format, the service name, the signal switches, their endpoints and the
# sampling ratio, the API access records with their header map and operation
# filter, and the forwarded headers. `service_scope` is kept so that a scope
# setting, which the library does not declare, would be classified if one were
# added.
OBSERVABILITY_FIELD_PREFIXES = (
    "log_",
    "structured_",
    "tracing_",
    "metrics_",
    "otlp_",
    "telemetry_",
    "trace_",
    "service_name",
    "service_scope",
    "access_log_",
    "forward_headers",
)

# Observability-family fields that no `observability` value sets, each with
# its reason. Adding a name here is a decision to leave the setting off the
# block, not a way to quiet the guard.
NOT_EXPOSED = {
    # Legacy-only: the deprecated telemetry.enabled sets it, while both
    # observability signals are off. The block's own switches are the
    # tracing_enabled and metrics_enabled rows.
    "telemetry_enabled": "set only by the deprecated telemetry.enabled",
}


def _leaf_paths(node: object, prefix: str = "") -> set[str]:
    """The dotted paths of a values subtree's leaves.

    A scalar, a list and an empty map are leaves: each is a value a chart user
    sets as a whole.
    """
    if not isinstance(node, dict) or not node:
        return {prefix}
    paths = set()
    for key, child in node.items():
        paths |= _leaf_paths(child, f"{prefix}.{key}" if prefix else key)
    return paths


def _observability_fields() -> set[str]:
    """The observability-family fields of the settings model, read off it."""
    return {
        name
        for name in Settings.model_fields
        if name.startswith(OBSERVABILITY_FIELD_PREFIXES)
    }


def _observability_paths(values: tuple[str, ...]) -> set[str]:
    """The paths under `observability` that a set of `--set` values sets.

    Plain `--set` spells a map entry one key below the map's path
    (`logging.access.headers.ua=user-agent`), so a path below a leaf of the
    values file counts as setting that leaf.
    """
    prefix = "observability."
    leaves = _leaf_paths(CHART_VALUES["observability"])
    paths = {
        value.split("=", 1)[0].removeprefix(prefix)
        for value in values
        if value.startswith(prefix)
    }
    return {
        next((leaf for leaf in leaves if path.startswith(f"{leaf}.")), path)
        for path in paths
    }


class TestEveryObservabilityValueHasARow:
    """The table's paths are exactly the leaves of the `observability` block.

    A value under the block with no row reaches no setting the guard knows of:
    it is dead config, as the former `endpoint.http` fields were.
    """

    def test_table_paths_equal_the_values_leaves(self):
        leaves = _leaf_paths(CHART_VALUES["observability"])
        rows = {row.path for row in OBSERVABILITY_VALUES}

        assert rows == leaves, (
            "observability values with no row (wire each one to a ConfigMap row "
            f"and add a row, or remove it): {sorted(leaves - rows)}; rows with no "
            f"observability value (drop them): {sorted(rows - leaves)}"
        )


class TestAllSignalsOnSetsEveryValue:
    """`ALL_SIGNALS_ON` and `ALL_SIGNALS_ON_EXCLUDE` together set every value in
    the table.

    The ConfigMap scans render them as the all-on cases, so a value both leave
    out is a conditional row those scans never see rendered. The two differ
    only in the operation filter's list, as the include and exclude lists
    cannot render together.
    """

    def test_set_paths_equal_the_table_paths(self):
        rows = {row.path for row in OBSERVABILITY_VALUES}
        paths = _observability_paths(ALL_SIGNALS_ON) | _observability_paths(
            ALL_SIGNALS_ON_EXCLUDE
        )

        assert paths == rows


@pytest.mark.parametrize("row", OBSERVABILITY_VALUES, ids=ROW_IDS)
class TestObservabilityRowNamesASetting:
    """Each row's env var is the one pydantic-settings reads for its field.

    That the field is declared on the settings model is checked by
    TestEveryObservabilitySettingIsClassified.
    """

    def test_env_var_is_the_field_name(self, row):
        assert row.env == f"{ENV_PREFIX}{row.field.upper()}"


@requires_helm
@pytest.mark.parametrize(("row", "sample"), ROW_SAMPLES)
class TestObservabilityValueRendersItsEnvVar:
    """Each value renders to its own env var while its condition holds."""

    def test_renders_the_sample(self, row, sample):
        extra_set, set_json = _sample_values(row, sample)
        data = settings_data(*extra_set, set_json=set_json)

        assert data.get(row.env) == sample.rendered


@requires_helm
@pytest.mark.parametrize(("row", "sample"), ROW_SAMPLES)
class TestObservabilityValueLoadsIntoSettings:
    """The rendered value loads into the settings as the value that was set.

    This fails when the chart renders a value in a form the library parses
    differently, or names an env var the library does not read.
    """

    def test_settings_load_the_sample(self, monkeypatch, row, sample):
        extra_set, set_json = _sample_values(row, sample)
        apply_rendered_data(monkeypatch, *extra_set, set_json=set_json)

        assert getattr(Settings(), row.field) == sample.loaded


class TestEveryObservabilitySettingIsClassified:
    """Every observability-family settings field is exposed or deliberately not.

    `Settings` extends the library's `CommonSettings`, so a pin bump that adds
    an observability setting lands here as a field no row and no `NOT_EXPOSED`
    entry names.
    """

    def test_classification_covers_the_model_exactly(self):
        fields = _observability_fields()
        classified = {row.field for row in OBSERVABILITY_VALUES} | set(NOT_EXPOSED)

        assert classified == fields, (
            "unclassified observability settings (expose each one through a "
            "values key, a ConfigMap row and a row, or record it in NOT_EXPOSED "
            f"with a reason): {sorted(fields - classified)}; classified names no "
            f"longer on the settings model (drop them): {sorted(classified - fields)}"
        )

    def test_not_exposed_names_no_row_field(self):
        rows = {row.field for row in OBSERVABILITY_VALUES}

        assert not rows & set(NOT_EXPOSED)
