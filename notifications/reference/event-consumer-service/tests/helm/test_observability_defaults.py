# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Nil-safety, the service name's fallback, and the explicit pod entries."""

import shutil

import pytest

from tests.helm.conftest import ALL_SIGNALS_ON
from tests.helm.observability_render import (
    AUTOSCALER,
    CONFIGMAP,
    ENV_SERVICE_NAME,
    ENV_STRUCTURED_LOGGING,
    ENV_TRACE_SAMPLING_RATIO,
    ENV_TRACING_ENABLED,
    ENV_TRACING_ENDPOINT,
    POD_SURFACES,
    SURFACES,
    documents,
    surface_containers,
    surface_env,
)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)

# The service name telemetry reports when observability.serviceName is blank:
# the chart's name.
CHART_NAME = "event-consumer-service"

NULL_BLOCKS = [
    "observability",
    "observability.headers",
    "observability.headers.forward",
    "observability.logging",
    "observability.logging.structured",
    "observability.logging.access",
    "observability.tracing",
    "observability.tracing.endpoint",
    "observability.metrics",
    "observability.metrics.endpoint",
]


@pytest.mark.parametrize("block", NULL_BLOCKS)
@pytest.mark.parametrize("surface", SURFACES)
class TestNullObservabilityBlock:
    """A block set to null renders the defaults, on every surface."""

    def test_renders_the_defaults(self, block, surface):
        assert surface_env((f"{block}=null",))[surface] == surface_env()[surface]


class TestServiceName:
    """The service name is trimmed, and a blank one falls back to the chart name."""

    @pytest.mark.parametrize("surface", SURFACES)
    def test_the_default_is_the_chart_name(self, surface):
        assert surface_env()[surface][ENV_SERVICE_NAME] == CHART_NAME

    @pytest.mark.parametrize("surface", SURFACES)
    @pytest.mark.parametrize(
        "set_values, set_strings",
        [
            pytest.param((), ("observability.serviceName=",), id="empty"),
            pytest.param((), ("observability.serviceName=   ",), id="whitespace"),
            pytest.param(("observability.serviceName=null",), (), id="null"),
        ],
    )
    def test_a_blank_name_renders_the_chart_name(
        self, surface, set_values, set_strings
    ):
        env = surface_env(set_values, set_strings)[surface]

        assert env[ENV_SERVICE_NAME] == CHART_NAME

    @pytest.mark.parametrize("surface", SURFACES)
    def test_surrounding_whitespace_is_trimmed(self, surface):
        env = surface_env((), ("observability.serviceName=  renamed  ",))[surface]

        assert env[ENV_SERVICE_NAME] == "renamed"


# --------------------------------------------------------------------------
# The explicit pod entries
# --------------------------------------------------------------------------


def _env_entry(surface: str, name: str, set_values=()) -> dict:
    [entry] = [
        e
        for e in surface_containers(documents(set_values))[surface]["env"]
        if e["name"] == name
    ]
    return entry


POD_ENTRIES = [ENV_STRUCTURED_LOGGING, ENV_SERVICE_NAME]


@pytest.mark.parametrize("surface", POD_SURFACES)
class TestExplicitPodEntries:
    """
    The autoscaler and the hook Job get the logging format and the service
    name as literal env entries, rendered by the ConfigMap rows' helpers, not
    through an envFrom of the settings ConfigMap.
    """

    @pytest.mark.parametrize("env", POD_ENTRIES)
    def test_the_entry_is_a_literal_value(self, surface, env):
        assert set(_env_entry(surface, env)) == {"name", "value"}

    def test_the_container_has_no_env_from(self, surface):
        assert "envFrom" not in surface_containers(documents())[surface]

    @pytest.mark.parametrize("env", POD_ENTRIES)
    @pytest.mark.parametrize(
        "set_values",
        [
            pytest.param((), id="default"),
            pytest.param(
                (
                    "observability.logging.structured.enabled=true",
                    "observability.serviceName=renamed-service",
                ),
                id="set",
            ),
        ],
    )
    def test_the_value_equals_the_configmap_row(self, surface, env, set_values):
        env_by_surface = surface_env(set_values)

        assert env_by_surface[surface][env] == env_by_surface[CONFIGMAP][env]


@pytest.mark.parametrize("surface", POD_SURFACES)
class TestStructuredLoggingDefault:
    def test_the_default_is_false(self, surface):
        assert surface_env()[surface][ENV_STRUCTURED_LOGGING] == "false"


class TestAutoscalerRendersNoTracingRows:
    """The autoscaler never traces, so it gets no tracing or sampling rows."""

    @pytest.mark.parametrize(
        "env", [ENV_TRACING_ENABLED, ENV_TRACING_ENDPOINT, ENV_TRACE_SAMPLING_RATIO]
    )
    def test_no_tracing_row(self, env):
        assert env not in surface_env(ALL_SIGNALS_ON)[AUTOSCALER]
