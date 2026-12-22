# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The defaults of the chart's `observability` block.

A null sub-block renders the defaults, and a blank service name renders the
chart's name.
"""

import pytest

from tests.helm.conftest import (
    DEFAULT_SAMPLING_RATIO,
    ENV_METRICS_ENABLED,
    ENV_SERVICE_NAME,
    ENV_TRACE_SAMPLING_RATIO,
    ENV_TRACING_ENABLED,
    METRICS_ON,
    TRACING_ON,
    requires_helm,
    settings_data,
)

# The service name telemetry reports when observability.serviceName is blank:
# the chart's name, which is also the name the service has always reported.
DEFAULT_SERVICE_NAME = "event-aggregation-service"


@requires_helm
class TestNullObservabilityBlock:
    """A null `observability` block or sub-block renders the defaults.

    `--set <key>=null` removes the key, as a null in a values file does.
    """

    @pytest.mark.parametrize(
        "null_value",
        [
            "observability=null",
            "observability.logging=null",
            "observability.logging.structured=null",
            "observability.logging.access=null",
            "observability.tracing=null",
            "observability.metrics=null",
            "observability.headers=null",
            "observability.headers.forward=null",
        ],
    )
    def test_renders_the_default_data(self, default_data, null_value):
        # A null serviceName is covered by TestServiceName.
        assert settings_data(null_value) == default_data

    def test_null_sampling_ratio_renders_the_default_with_tracing_on(self):
        # The default render has no ratio row, so a null ratio is checked with
        # tracing on, where the row reads the absent key nil-safely.
        data = settings_data(*TRACING_ON, "observability.tracing.samplingRatio=null")

        assert data[ENV_TRACE_SAMPLING_RATIO] == DEFAULT_SAMPLING_RATIO

    @pytest.mark.parametrize(
        ("values", "env"),
        [
            (("observability.tracing=null", *METRICS_ON), ENV_TRACING_ENABLED),
            (("observability.metrics=null", *TRACING_ON), ENV_METRICS_ENABLED),
        ],
        ids=["null-tracing", "null-metrics"],
    )
    def test_null_signal_renders_its_flag_off(self, values, env):
        assert settings_data(*values)[env] == "false"


@requires_helm
class TestServiceName:
    """OMNI_EVENTS_SERVICE_NAME is never empty.

    The value is trimmed, and a blank or absent one renders the chart's name,
    so telemetry keeps reporting the service under the name it always has.
    """

    def test_default_render_is_the_chart_name(self, default_data):
        assert default_data[ENV_SERVICE_NAME] == DEFAULT_SERVICE_NAME

    @pytest.mark.parametrize(
        ("extra_set", "set_string"),
        [
            ((), ("observability.serviceName=",)),
            ((), ("observability.serviceName=   ",)),
            (("observability.serviceName=null",), ()),
        ],
        ids=["empty", "whitespace", "null"],
    )
    def test_blank_value_renders_the_chart_name(self, extra_set, set_string):
        data = settings_data(*extra_set, set_string=set_string)

        assert data[ENV_SERVICE_NAME] == DEFAULT_SERVICE_NAME

    def test_value_is_trimmed(self):
        data = settings_data(set_string=("observability.serviceName= custom ",))

        assert data[ENV_SERVICE_NAME] == "custom"
