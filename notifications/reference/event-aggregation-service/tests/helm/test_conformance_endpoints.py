# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The conformance chart's defaults match what the service chart deploys.

The service chart's Service exposes REST on `rest.port`; the conformance chart
points its Job at a hard-coded URL. Rendering both keeps the two defaults from
drifting apart again (the conformance chart once targeted :8001 while the
Service served :8000).

The conformance chart also tells the suite the service's REST request-body
limit, which the suite expects to refuse one byte over with 413 and accept
exactly. Helm decodes a number from the values as a float, so the chart renders
the limit as written in exponent notation (`4.194304e+06`). The tests therefore
compare the number the suite reads from the rendered value, through the suite's
own configuration parse, rather than the rendered string: the default must be
the service chart's default limit, and an override must be the operator's value.
"""

import importlib.util
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests.helm.conftest import (
    CHART_PATH,
    render,
    requires_helm,
    settings_data,
    single_document,
)

pytestmark = requires_helm

CONFORMANCE_CHART = CHART_PATH.parent / "event-aggregation-conformance-tests"

# The conformance suite's configuration module, which parses the limit at import.
SUITE_CONFTEST = (
    Path(__file__).resolve().parents[2]
    / "conformance_tests/src/conformance_tests/conftest.py"
)
LIMIT_VARIABLE = "CONFORMANCE_REST_MAX_REQUEST_BYTES"


def suite_limit(rendered: str | None, monkeypatch) -> int:
    """Return the limit the conformance suite reads from a rendered env value.

    The suite's configuration module is loaded afresh by file location with the
    value in its environment (or the variable unset when ``rendered`` is None),
    so the parse is the one the suite runs at collection. The service's own
    generated ``nvidia`` package supplies the stubs that module imports.
    """
    if rendered is None:
        monkeypatch.delenv(LIMIT_VARIABLE, raising=False)
    else:
        monkeypatch.setenv(LIMIT_VARIABLE, rendered)
    spec = importlib.util.spec_from_file_location(
        "conformance_suite_conftest", SUITE_CONFTEST
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.REST_MAX_REQUEST_BYTES


def render_conformance_env(*extra_args: str) -> dict[str, str]:
    """Render the conformance Job and return its container's env as a mapping."""
    result = subprocess.run(
        [
            "helm",
            "template",
            "ct",
            str(CONFORMANCE_CHART),
            "--show-only",
            "templates/job.yaml",
            *extra_args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    job = single_document(result.stdout, "Job")
    container = job["spec"]["template"]["spec"]["containers"][0]
    return {entry["name"]: entry.get("value") for entry in container["env"]}


@pytest.fixture(scope="module")
def service_rest_port() -> int:
    service = single_document(render(show_only="templates/service.yaml"), "Service")
    return next(p["port"] for p in service["spec"]["ports"] if p["name"] == "http")


@pytest.fixture(scope="module")
def conformance_env() -> dict[str, str]:
    return render_conformance_env()


class TestConformanceEndpoints:
    def test_rest_endpoint_uses_the_service_rest_port(
        self, conformance_env, service_rest_port
    ):
        url = conformance_env["CONFORMANCE_REST_ENDPOINT"]
        assert urlsplit(url).port == service_rest_port

    def test_health_endpoint_uses_the_service_rest_port(
        self, conformance_env, service_rest_port
    ):
        url = conformance_env["CONFORMANCE_HEALTH_ENDPOINT"]
        assert urlsplit(url).port == service_rest_port


class TestConformanceRestMaxRequestBytes:
    def test_default_is_read_as_the_service_default_limit(
        self, conformance_env, monkeypatch
    ):
        service_limit = int(settings_data()["OMNI_EVENTS_REST_MAX_REQUEST_BYTES"])
        rendered = conformance_env.get(LIMIT_VARIABLE)
        assert suite_limit(rendered, monkeypatch) == service_limit

    def test_override_is_read_as_the_operator_value(self, monkeypatch):
        env = render_conformance_env(
            "--set-json", "service.restMaxRequestBytes=7340032"
        )
        assert suite_limit(env.get(LIMIT_VARIABLE), monkeypatch) == 7340032
