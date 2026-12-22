# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The trace sampling ratio: a number from 0 to 1 that a float64 represents."""

import shutil

import pytest
from notification_common.config.common_settings import CommonSettings

from tests.helm.conftest import TRACING_ON, use_as_environment
from tests.helm.observability_render import (
    ENV_TRACE_SAMPLING_RATIO,
    configmap,
    render_error,
)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)

# Text that overflows a float64 although its exponent is negative: a mantissa
# of 401 digits scaled down by ten is still about 1e399. It converts to 0, so it
# is refused like "1e400".
OVERFLOW_WITH_NEGATIVE_EXPONENT = "1" + "0" * 400 + "e-1"


class TestTraceSamplingRatio:
    """
    The ratio renders only under observability.tracing, as given and trimmed,
    and only as a number from 0 to 1 that a float64 represents; anything else,
    nonzero text that converts to 0 (an overflow, or an underflow the service
    would read as 0) included, fails the render while tracing is on. One
    passing and one failing case per rule.
    """

    REFUSAL = "observability.tracing.samplingRatio must be a number from 0 to 1"

    @staticmethod
    def _ratio(text: str) -> str:
        data = configmap(TRACING_ON, (f"observability.tracing.samplingRatio={text}",))
        return data[ENV_TRACE_SAMPLING_RATIO]

    @staticmethod
    def _refusal(text: str) -> str:
        return render_error(
            TRACING_ON, (f"observability.tracing.samplingRatio={text}",)
        )

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("1", id="one"),
            pytest.param("0", id="zero"),
            pytest.param("0.25", id="decimal"),
            pytest.param(".5", id="leading-point"),
            pytest.param("+0.5", id="plus-sign"),
            pytest.param("2.5e-1", id="exponent"),
            # The smallest denormal, which a float64 still represents as
            # nonzero: the passing side of the underflow refusal.
            pytest.param("5e-324", id="denormal"),
        ],
    )
    def test_a_ratio_from_0_to_1_renders_as_given(self, text):
        assert self._ratio(text) == text

    def test_surrounding_whitespace_is_trimmed(self):
        assert self._ratio(" 0.5 ") == "0.5"

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("abc", id="not-a-number"),
            pytest.param("", id="empty"),
            pytest.param("   ", id="whitespace"),
            pytest.param("1.5", id="above-one"),
            pytest.param("-0.5", id="negative"),
            pytest.param("-0", id="negative-zero"),
            pytest.param("0.2_5", id="digit-grouping"),
            pytest.param("1e400", id="float64-overflow"),
            pytest.param(
                OVERFLOW_WITH_NEGATIVE_EXPONENT, id="overflow-with-negative-exponent"
            ),
            pytest.param("1e-400", id="underflow"),
            pytest.param("nan", id="nan"),
            pytest.param("inf", id="inf"),
        ],
    )
    def test_anything_else_fails_the_render(self, text):
        assert self.REFUSAL in self._refusal(text)

    def test_a_number_value_renders(self):
        # --set reads 0.5 as a YAML number, which the helper prints back.
        data = configmap((*TRACING_ON, "observability.tracing.samplingRatio=0.5"))

        assert data[ENV_TRACE_SAMPLING_RATIO] == "0.5"

    def test_an_absent_ratio_renders_the_default(self):
        data = configmap((*TRACING_ON, "observability.tracing.samplingRatio=null"))

        assert data[ENV_TRACE_SAMPLING_RATIO] == "1.0"

    def test_an_invalid_ratio_renders_while_tracing_is_off(self):
        # The value is not read while tracing is off, so it does not fail.
        data = configmap((), ("observability.tracing.samplingRatio=abc",))

        assert ENV_TRACE_SAMPLING_RATIO not in data

    def test_the_refusal_quotes_the_value(self):
        assert '(got "1.5")' in self._refusal("1.5")

    def test_the_underflow_refusal_says_to_write_0(self):
        # The service would read an underflow as 0, so the message says how to
        # write that ratio instead.
        assert "write 0 instead" in self._refusal("1e-400")

    @pytest.mark.parametrize("text", ["1", "5e-324"])
    def test_a_rendered_ratio_loads(self, monkeypatch, text):
        data = configmap(TRACING_ON, (f"observability.tracing.samplingRatio={text}",))
        use_as_environment(monkeypatch, data)

        assert CommonSettings().trace_sampling_ratio == float(text)
