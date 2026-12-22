# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The trace sampling ratio of the chart's `observability` block.

The ratio renders only under observability.tracing, and only as a number
from 0 to 1 that a float64 represents.
"""

import pytest

from app.config.settings import Settings
from tests.helm.conftest import (
    DEFAULT_SAMPLING_RATIO,
    ENV_TRACE_SAMPLING_RATIO,
    LEGACY_TELEMETRY_ON,
    METRICS_ON,
    TRACING_ON,
    apply_rendered_data,
    render_error,
    requires_helm,
    settings_data,
)

# Renders in which observability.tracing is off, some with a ratio set; the
# deprecated block's switch turns tracing on without the ratio row. An invalid
# ratio is among them: it is not checked while the row is not rendered.
RATIO_ABSENT_RENDERS = {
    "default": (),
    "metrics-only": METRICS_ON,
    "legacy-on": LEGACY_TELEMETRY_ON,
    "metrics-only-with-ratio": (
        *METRICS_ON,
        "observability.tracing.samplingRatio=0.25",
    ),
    "legacy-on-with-ratio": (
        *LEGACY_TELEMETRY_ON,
        "observability.tracing.samplingRatio=0.25",
    ),
    "default-with-invalid-ratio": ("observability.tracing.samplingRatio=abc",),
    "metrics-only-with-invalid-ratio": (
        *METRICS_ON,
        "observability.tracing.samplingRatio=abc",
    ),
}


def _sampling_ratio_message(given: str) -> str:
    """The render error for a ratio that is not a number from 0 to 1."""
    return (
        "observability.tracing.samplingRatio must be a number from 0 to 1, "
        f'such as "0.25" (got "{given}")'
    )


RATIO = "observability.tracing.samplingRatio"

# Text that overflows a float64 although its exponent is negative: a mantissa
# of 401 digits scaled down by ten is still about 1e399. It converts to 0, so it
# is refused like "1e400".
OVERFLOW_WITH_NEGATIVE_EXPONENT = "1" + "0" * 400 + "e-1"

# Ratios the chart renders while tracing is on. Each row holds the plain --set
# values, the other render options (--set-string or --set-json), the rendered
# text and the loaded value. Each is the passing side of a refusal rule below:
# "0.25" of not-a-number, the string "1" (the value the deployment repository
# sets) of above-1, the number 0 of below-0 and negative-zero, and "5e-324",
# the smallest denormal, which a float64 still represents as nonzero, of the
# refusal of nonzero text that converts to 0. The --set-json row feeds the
# ratio as a float64, which is how Helm reads a decimal in a values file;
# plain --set leaves a decimal a string.
ACCEPTED_RATIOS = [
    pytest.param((), {"set_string": (f"{RATIO}=0.25",)}, "0.25", 0.25, id="0.25"),
    pytest.param((), {"set_string": (f"{RATIO}=1",)}, "1", 1.0, id="string-1"),
    pytest.param((f"{RATIO}=0",), {}, "0", 0.0, id="0"),
    pytest.param(
        (), {"set_string": (f"{RATIO}=5e-324",)}, "5e-324", 5e-324, id="denormal"
    ),
    pytest.param(
        (), {"set_json": (f"{RATIO}=0.000001",)}, "1e-06", 1e-06, id="float64"
    ),
]


@requires_helm
class TestTraceSamplingRatio:
    """The ratio row renders only under observability.tracing, and only a
    number from 0 to 1 that a float64 represents.

    The service refuses a ratio outside 0..1 when its settings load, so the
    chart fails the render instead of crash-looping the pods. Nonzero text that
    converts to 0 (an overflow, or an underflow the service would read as 0) is
    refused too. Without
    observability.tracing the row is absent, so tracing turned on through the
    deprecated `telemetry` block keeps the service's default sampler.
    """

    @pytest.mark.parametrize(
        "values", list(RATIO_ABSENT_RENDERS.values()), ids=list(RATIO_ABSENT_RENDERS)
    )
    def test_render_without_observability_tracing_carries_no_ratio(self, values):
        assert ENV_TRACE_SAMPLING_RATIO not in settings_data(*values)

    def test_tracing_on_renders_the_default_ratio(self):
        data = settings_data(*TRACING_ON)

        assert data[ENV_TRACE_SAMPLING_RATIO] == DEFAULT_SAMPLING_RATIO

    @pytest.mark.parametrize(
        ("extra_set", "options", "rendered", "loaded"), ACCEPTED_RATIOS
    )
    def test_accepted_ratio_renders_as_given(
        self, extra_set, options, rendered, loaded
    ):
        data = settings_data(*TRACING_ON, *extra_set, **options)

        assert data[ENV_TRACE_SAMPLING_RATIO] == rendered

    @pytest.mark.parametrize(
        ("extra_set", "options", "rendered", "loaded"), ACCEPTED_RATIOS
    )
    def test_accepted_ratio_loads_into_settings(
        self, monkeypatch, extra_set, options, rendered, loaded
    ):
        apply_rendered_data(monkeypatch, *TRACING_ON, *extra_set, **options)

        assert Settings().trace_sampling_ratio == loaded

    @pytest.mark.parametrize(
        ("value", "given"),
        [
            ("abc", "abc"),
            ("nan", "nan"),
            ("", ""),
            ("   ", ""),
            ("-0.5", "-0.5"),
            ("-0", "-0"),
            ("1.5", "1.5"),
            ("1e400", "1e400"),
            (OVERFLOW_WITH_NEGATIVE_EXPONENT, OVERFLOW_WITH_NEGATIVE_EXPONENT),
            ("1e-400", "1e-400"),
        ],
        ids=[
            "not-a-number",
            "nan",
            "empty",
            "whitespace",
            "below-0",
            "negative-zero",
            "above-1",
            "overflow",
            "overflow-with-negative-exponent",
            "underflow",
        ],
    )
    def test_refused_ratio_fails_render(self, value, given):
        error = render_error(*TRACING_ON, set_string=(f"{RATIO}={value}",))

        assert _sampling_ratio_message(given) in error

    def test_underflow_refusal_says_to_write_0(self):
        # The service would read an underflow as 0, so the message says how
        # to write that ratio instead.
        error = render_error(*TRACING_ON, set_string=(f"{RATIO}=1e-400",))

        assert "write 0 instead" in error

    def test_refused_float64_ratio_fails_render(self):
        error = render_error(*TRACING_ON, set_json=(f"{RATIO}=1.5",))

        assert _sampling_ratio_message("1.5") in error
