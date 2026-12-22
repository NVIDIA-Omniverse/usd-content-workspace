# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The header rows of the chart's `observability` block.

The access-record header map renders only while access records are on and
only as a map of string to string, and the forwarded headers render only as
a list of single header names.
"""

import json

import pytest

from app.config.settings import Settings
from tests.helm.conftest import (
    ACCESS_RECORDS_ON,
    ENV_ACCESS_LOG_ENABLED,
    ENV_ACCESS_LOG_HEADERS,
    ENV_FORWARD_HEADERS,
    apply_rendered_data,
    render_error,
    requires_helm,
    settings_data,
)

ACCESS_HEADERS = "observability.logging.access.headers"
FORWARD = "observability.headers.forward"


@requires_helm
class TestAccessLogRows:
    """The access-records switch renders always; the header map only while
    access records are on, as a JSON object, `{}` when it is unset or null."""

    def test_switch_is_off_by_default(self, default_data):
        assert default_data[ENV_ACCESS_LOG_ENABLED] == "false"

    def test_no_header_map_row_while_access_records_are_off(self, default_data):
        assert ENV_ACCESS_LOG_HEADERS not in default_data

    def test_header_map_defaults_to_an_empty_object(self):
        assert settings_data(*ACCESS_RECORDS_ON)[ENV_ACCESS_LOG_HEADERS] == "{}"

    def test_null_header_map_renders_an_empty_object(self):
        data = settings_data(*ACCESS_RECORDS_ON, f"{ACCESS_HEADERS}=null")

        assert data[ENV_ACCESS_LOG_HEADERS] == "{}"

    def test_default_header_map_loads_empty(self, monkeypatch):
        apply_rendered_data(monkeypatch, *ACCESS_RECORDS_ON)

        assert Settings().access_log_headers == {}


@requires_helm
class TestAccessLogHeaderRefusals:
    """While access records are on, a header map that is not string to string
    fails the render, naming the field, never a header it maps."""

    @staticmethod
    def _refusal(headers: str) -> str:
        return render_error(
            *ACCESS_RECORDS_ON, set_json=(f"{ACCESS_HEADERS}={headers}",)
        )

    @pytest.mark.parametrize(
        "headers",
        [
            pytest.param('["x-sentinel-header"]', id="list"),
            pytest.param('"x-sentinel-header"', id="string"),
        ],
    )
    def test_non_map_is_refused(self, headers):
        assert f"{ACCESS_HEADERS} must be a map" in self._refusal(headers)

    def test_non_string_header_is_refused_naming_its_field(self):
        error = self._refusal('{"ua": 5}')

        assert f"{ACCESS_HEADERS}.ua must be a request header name (a string)" in error

    def test_refusal_does_not_quote_the_value(self):
        assert "x-sentinel" not in self._refusal('["x-sentinel-header"]')

    def test_refused_map_renders_while_access_records_are_off(self):
        # The map is read only while access records are on.
        data = settings_data(set_json=(f'{ACCESS_HEADERS}={{"ua": 5}}',))

        assert ENV_ACCESS_LOG_HEADERS not in data


@requires_helm
class TestForwardHeadersRow:
    """The forwarded-headers row renders always, comma-separated, and `""`,
    which forwards nothing, when the list is unset, empty or null."""

    def test_default_forwards_nothing(self, default_data):
        assert default_data[ENV_FORWARD_HEADERS] == ""

    def test_empty_list_forwards_nothing(self):
        data = settings_data(set_json=(f"{FORWARD}=[]",))

        assert data[ENV_FORWARD_HEADERS] == ""

    def test_default_loads_an_empty_list(self, monkeypatch):
        apply_rendered_data(monkeypatch)

        assert Settings().forward_headers == []


@requires_helm
class TestForwardHeadersRefusals:
    """A forward list the service could not read as the names it lists fails
    the render, naming the entry's index, never its value."""

    @staticmethod
    def _refusal(forward: str) -> str:
        return render_error(set_json=(f"{FORWARD}={forward}",))

    @pytest.mark.parametrize(
        "forward",
        [
            pytest.param('"x-request-id"', id="string"),
            pytest.param('{"a": "x-request-id"}', id="map"),
        ],
    )
    def test_non_list_is_refused(self, forward):
        assert f"{FORWARD} must be a list" in self._refusal(forward)

    def test_non_string_entry_is_refused(self):
        error = self._refusal("[1]")

        assert f"{FORWARD}[0] must be a request header name (a string)" in error

    @pytest.mark.parametrize(
        "entry",
        [
            pytest.param("", id="blank"),
            pytest.param("   ", id="whitespace"),
            pytest.param("x-sentinel-a,x-sentinel-b", id="comma"),
        ],
    )
    def test_entry_that_is_not_one_name_is_refused(self, entry):
        error = self._refusal(json.dumps(["x-request-id", entry]))

        assert (
            f"{FORWARD}[1] must be one header name: it is empty or contains a comma"
            in error
        )

    def test_refusal_does_not_quote_the_entry(self):
        assert "x-sentinel" not in self._refusal(json.dumps(["x-sentinel-a,b"]))
