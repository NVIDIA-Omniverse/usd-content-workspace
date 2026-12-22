# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared scaffolding for the chart-render tests.

Every module in this directory does the same four things: locate the chart,
skip itself when the helm CLI is absent, shell out to `helm template`, and pull
a single manifest of a known kind out of a `--show-only` render. That block was
copy-pasted across three modules before it was hoisted here.

Smaller pieces are shared too: `render_error`, which returns the message of a
render the chart refuses; `ENV_PREFIX` and the module-scoped
`default_data` fixture (the stock settings ConfigMap data), which several
modules read; `apply_rendered_data`, which loads a rendered settings ConfigMap
into the environment for the modules that build the service's settings models
from it; `http_health_probe` / `HTTP_HEALTH_PROBES`, the probe overrides a
render needs before it may turn gRPC health checking off; and the observability
render values (`TRACING_ON`, `METRICS_ON`, `ACCESS_RECORDS_ON`,
`ALL_SIGNALS_ON`, `ALL_SIGNALS_ON_EXCLUDE`, `LEGACY_TELEMETRY_ON`), which select
each branch of the ConfigMap's observability rows. The observability modules
also share the env vars those rows render (`ENV_TELEMETRY_ENABLED` through
`ENV_ACCESS_LOG_EXCLUDE_OPERATIONS`), the service's published operation names
(`PUBLISH_EVENT`, `BATCH_PUBLISH_EVENTS`), `DEFAULT_SAMPLING_RATIO`, the ratio
rendered when none is set, and `CHART_VALUES`, the chart's values.yaml as
`_load_values` parses it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from app.config.settings import Settings
from app.lib.observability.access_log_hooks import BATCH_PUBLISH_EVENTS, PUBLISH_EVENT

CHART_PATH = Path(__file__).resolve().parents[2] / "helm" / "event-aggregation-service"
DEPLOYMENT_TEMPLATE = "templates/deployment.yaml"
SETTINGS_CONFIGMAP_TEMPLATE = "templates/settings-configmap.yaml"

# Read the env-var prefix off the settings model rather than hardcoding
# "OMNI_EVENTS_", so a prefix change in notification-common surfaces in the
# tests instead of leaving them comparing against a stale literal.
ENV_PREFIX = Settings.model_config["env_prefix"]

# Bound by each module as `pytestmark = requires_helm`. A bare `pytestmark` in a
# conftest does NOT propagate: pytest reads that name off the test module
# itself, so the condition is defined once here and applied per module.
requires_helm = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


def render_raw(
    *extra_set: str,
    show_only: str | None = None,
    set_string: tuple[str, ...] = (),
    set_json: tuple[str, ...] = (),
) -> subprocess.CompletedProcess:
    """Run `helm template` and return the CompletedProcess unchecked.

    The checked wrappers below assert the exit status: `render_error` for the
    render-time guard tests, which expect a NON-zero exit, and `render` for the
    success-path renders. `set_string` passes values through `--set-string`,
    which keeps a "true" or "null" a string. `set_json` passes them through
    `--set-json`, which keeps a decimal such as 0.25 a number, as a values file
    does; plain `--set` leaves a decimal a string.
    """
    args = ["helm", "template", "ea", str(CHART_PATH), "--namespace", "storage-api"]
    if show_only is not None:
        args.extend(["--show-only", show_only])
    for kv in extra_set:
        args.extend(["--set", kv])
    for kv in set_string:
        args.extend(["--set-string", kv])
    for kv in set_json:
        args.extend(["--set-json", kv])
    return subprocess.run(args, capture_output=True, text=True)


def render_error(
    *extra_set: str,
    show_only: str | None = None,
    set_string: tuple[str, ...] = (),
    set_json: tuple[str, ...] = (),
) -> str:
    """Run `helm template`, assert it failed, and return its stderr.

    For the render-time guard tests, which assert on the message a refused
    render names.
    """
    result = render_raw(
        *extra_set, show_only=show_only, set_string=set_string, set_json=set_json
    )
    assert result.returncode != 0, f"render unexpectedly succeeded:\n{result.stdout}"
    return result.stderr


def render(
    *extra_set: str,
    show_only: str | None = None,
    set_string: tuple[str, ...] = (),
    set_json: tuple[str, ...] = (),
) -> str:
    """Run `helm template`, assert it succeeded, and return its stdout."""
    result = render_raw(
        *extra_set, show_only=show_only, set_string=set_string, set_json=set_json
    )
    assert result.returncode == 0, (
        f"helm template failed:\nstdout:\n{result.stdout}\n" f"stderr:\n{result.stderr}"
    )
    return result.stdout


def settings_data(
    *extra_set: str, set_string: tuple[str, ...] = (), set_json: tuple[str, ...] = ()
) -> dict:
    """Render the settings ConfigMap and return its `data` mapping."""
    output = render(
        *extra_set,
        show_only=SETTINGS_CONFIGMAP_TEMPLATE,
        set_string=set_string,
        set_json=set_json,
    )
    return single_document(output, "ConfigMap")["data"]


@pytest.fixture(scope="module")
def default_data() -> dict:
    """The settings ConfigMap data of a stock render. Read-only; shared."""
    return settings_data()


def single_document(output: str, kind: str) -> dict:
    """Return the one manifest in a scoped render, asserting its kind.

    The kind assertion is what keeps a `--show-only` path typo from silently
    handing a test some other template's document.
    """
    docs = [d for d in yaml.safe_load_all(output) if d]
    assert len(docs) == 1, f"expected exactly one document, got {len(docs)}:\n{output}"
    assert docs[0]["kind"] == kind, f"unexpected kind:\n{output}"
    return docs[0]


def apply_rendered_data(
    monkeypatch,
    *extra_set: str,
    set_string: tuple[str, ...] = (),
    set_json: tuple[str, ...] = (),
) -> dict:
    """Replace every OMNI_EVENTS_* variable with the rendered ConfigMap data.

    Clearing first matters: a variable inherited from the test process (the
    root conftest sets some) would otherwise stand in for a row the render
    dropped or misspelled, and the settings would load as if the row were fine.
    Returns the rendered data.
    """
    for key in [k for k in os.environ if k.startswith(ENV_PREFIX)]:
        monkeypatch.delenv(key)
    data = settings_data(*extra_set, set_string=set_string, set_json=set_json)
    for key, value in data.items():
        if key.startswith(ENV_PREFIX):
            monkeypatch.setenv(key, value)
    return data


REST_HEALTH_PATH = "/api/v1beta/health"

# The container port name of the REST server, as the values.yaml probe
# override snippet uses it. The chart sets that port from rest.port.
REST_PORT_NAME = "http"


def http_health_probe(probe: str) -> tuple[str, ...]:
    """The `--set` values that swap one probe's grpc handler for an httpGet.

    The httpGet targets the REST health path on the container's named REST
    port. `<probe>.grpc=null` is what removes the chart's default grpc handler:
    Helm merges an override into the chart's probe map, so an httpGet alone
    would sit beside that handler rather than replace it.
    """
    return (
        f"{probe}.grpc=null",
        f"{probe}.httpGet.path={REST_HEALTH_PATH}",
        f"{probe}.httpGet.port={REST_PORT_NAME}",
    )


# Both probes moved off gRPC health, which the chart requires before it renders
# service.grpc.healthCheckingEnabled=false.
HTTP_HEALTH_PROBES = (
    *http_health_probe("livenessProbe"),
    *http_health_probe("readinessProbe"),
)

# The two observability endpoints the renders below set. They differ from each
# other and from the deprecated telemetry block's defaults, so a row that reads
# the wrong signal's endpoint, or the legacy one, renders a value no test
# expects.
TRACING_ENDPOINT = "http://tracing-collector:4317"
METRICS_ENDPOINT = "http://metrics-collector:4317"

# Each observability signal turned on with its endpoint set. The chart refuses
# an enabled signal without an endpoint, so the endpoint is part of the switch.
TRACING_ON = (
    "observability.tracing.enabled=true",
    f"observability.tracing.endpoint.grpc={TRACING_ENDPOINT}",
)
METRICS_ON = (
    "observability.metrics.enabled=true",
    f"observability.metrics.endpoint.grpc={METRICS_ENDPOINT}",
)

# API access records turned on. The header map row renders only then.
ACCESS_RECORDS_ON = ("observability.logging.access.enabled=true",)

# The observability values every all-on render sets, away from their defaults.
# The access-record header map is set one key below its values path, as plain
# `--set` spells a map entry, and the forwarded headers with `--set`'s list
# syntax.
_ALL_SIGNALS_ON_COMMON = (
    *TRACING_ON,
    *METRICS_ON,
    *ACCESS_RECORDS_ON,
    "observability.logging.level=DEBUG",
    "observability.logging.structured.enabled=true",
    "observability.logging.access.headers.ua=user-agent",
    "observability.serviceName=all-signals-on-service",
    "observability.tracing.samplingRatio=0.5",
    "observability.headers.forward={x-request-id}",
)

# Every observability value set away from its default, in two renders: the
# operation filter's include and exclude lists cannot render together, so
# `ALL_SIGNALS_ON` sets the include list and `ALL_SIGNALS_ON_EXCLUDE` the
# exclude list. test_observability_values.py checks that the two together set
# every value in its table, so a value added there must be added here too.
ALL_SIGNALS_ON = (
    *_ALL_SIGNALS_ON_COMMON,
    f"observability.logging.access.operations.include={{{PUBLISH_EVENT}}}",
)
ALL_SIGNALS_ON_EXCLUDE = (
    *_ALL_SIGNALS_ON_COMMON,
    f"observability.logging.access.operations.exclude={{{BATCH_PUBLISH_EVENTS}}}",
)

# The deprecated telemetry block's master switch, with both observability
# signals left off so that the legacy branch renders.
LEGACY_TELEMETRY_ON = ("telemetry.enabled=true",)

ENV_TELEMETRY_ENABLED = f"{ENV_PREFIX}TELEMETRY_ENABLED"
ENV_TRACING_ENABLED = f"{ENV_PREFIX}TRACING_ENABLED"
ENV_METRICS_ENABLED = f"{ENV_PREFIX}METRICS_ENABLED"
ENV_TRACING_ENDPOINT = f"{ENV_PREFIX}OTLP_TRACING_ENDPOINT"
ENV_METRICS_ENDPOINT = f"{ENV_PREFIX}OTLP_METRICS_ENDPOINT"
ENV_SERVICE_NAME = f"{ENV_PREFIX}SERVICE_NAME"
ENV_TRACE_SAMPLING_RATIO = f"{ENV_PREFIX}TRACE_SAMPLING_RATIO"
ENV_STRUCTURED_LOGGING = f"{ENV_PREFIX}STRUCTURED_LOGGING"
ENV_ACCESS_LOG_ENABLED = f"{ENV_PREFIX}ACCESS_LOG_ENABLED"
ENV_ACCESS_LOG_HEADERS = f"{ENV_PREFIX}ACCESS_LOG_HEADERS"
ENV_FORWARD_HEADERS = f"{ENV_PREFIX}FORWARD_HEADERS"
ENV_ACCESS_LOG_INCLUDE_OPERATIONS = f"{ENV_PREFIX}ACCESS_LOG_INCLUDE_OPERATIONS"
ENV_ACCESS_LOG_EXCLUDE_OPERATIONS = f"{ENV_PREFIX}ACCESS_LOG_EXCLUDE_OPERATIONS"

# The ratio rendered when observability.tracing.samplingRatio is absent.
DEFAULT_SAMPLING_RATIO = "1.0"


def _load_values() -> dict:
    with open(CHART_PATH / "values.yaml") as values_file:
        return yaml.safe_load(values_file)


CHART_VALUES = _load_values()
