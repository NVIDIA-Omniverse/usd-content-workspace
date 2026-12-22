# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The access-record and forwarded-headers rows, and their refusals."""

import json
import shutil

import pytest

from app.config.settings import Settings
from tests.helm.conftest import use_as_environment
from tests.helm.observability_render import (
    ACCESS_LOGS_ON,
    ENV_ACCESS_LOG_ENABLED,
    ENV_ACCESS_LOG_HEADERS,
    ENV_FORWARD_HEADERS,
    POD_SURFACES,
    configmap,
    render_error,
    surface_env,
)

pytestmark = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


class TestAccessLogRows:
    """
    The access-records switch renders always; the header map only while the
    records are on, as a JSON object; neither reaches the autoscaler or the
    hook Job, which write no access records.
    """

    def test_the_switch_is_off_by_default(self):
        assert configmap()[ENV_ACCESS_LOG_ENABLED] == "false"

    def test_no_header_map_row_while_the_records_are_off(self):
        assert ENV_ACCESS_LOG_HEADERS not in configmap()

    def test_the_header_map_defaults_to_an_empty_object(self):
        assert configmap(ACCESS_LOGS_ON)[ENV_ACCESS_LOG_HEADERS] == "{}"

    def test_the_default_header_map_loads_empty(self, monkeypatch):
        use_as_environment(monkeypatch, configmap(ACCESS_LOGS_ON))

        assert Settings().access_log_headers == {}

    def test_a_null_header_map_renders_an_empty_object(self):
        data = configmap((*ACCESS_LOGS_ON, "observability.logging.access.headers=null"))

        assert data[ENV_ACCESS_LOG_HEADERS] == "{}"

    def test_a_null_header_map_loads_empty(self, monkeypatch):
        data = configmap((*ACCESS_LOGS_ON, "observability.logging.access.headers=null"))
        use_as_environment(monkeypatch, data)

        assert Settings().access_log_headers == {}

    @pytest.mark.parametrize("surface", POD_SURFACES)
    @pytest.mark.parametrize("env", [ENV_ACCESS_LOG_ENABLED, ENV_ACCESS_LOG_HEADERS])
    def test_no_pod_gets_an_access_row(self, surface, env):
        assert env not in surface_env(ACCESS_LOGS_ON)[surface]


class TestAccessLogHeaderRefusals:
    """
    While the records are on, a header map that is not string to string, or
    that copies Last-Event-ID (the reconnect token) in any case, fails the
    render naming the field, never the header it maps.
    """

    LAST_EVENT_ID_REFUSAL = "names the Last-Event-ID header"

    @staticmethod
    def _refusal(headers: str) -> str:
        return render_error(
            ACCESS_LOGS_ON,
            set_json=(f"observability.logging.access.headers={headers}",),
        )

    @pytest.mark.parametrize(
        "header", ["Last-Event-ID", "last-event-id", "LAST-EVENT-ID"]
    )
    def test_last_event_id_is_refused_in_any_case(self, header):
        error = self._refusal(json.dumps({"resume": header}))

        assert self.LAST_EVENT_ID_REFUSAL in error

    def test_the_refusal_names_the_field(self):
        error = self._refusal(json.dumps({"resume": "last-event-id"}))

        assert "observability.logging.access.headers.resume names" in error

    def test_a_list_is_refused(self):
        error = self._refusal('["user-agent"]')

        assert "observability.logging.access.headers must be a map" in error

    def test_a_non_string_header_is_refused(self):
        error = self._refusal('{"ua": 5}')

        assert (
            "observability.logging.access.headers.ua must be a request header "
            "name (a string)" in error
        )

    def test_a_string_map_renders(self):
        data = configmap(
            ACCESS_LOGS_ON,
            set_json=('observability.logging.access.headers={"ua": "user-agent"}',),
        )

        assert json.loads(data[ENV_ACCESS_LOG_HEADERS]) == {"ua": "user-agent"}

    def test_a_refused_map_renders_while_the_records_are_off(self):
        # The map is not read while the records are off.
        data = configmap(
            set_json=('observability.logging.access.headers={"r": "Last-Event-ID"}',)
        )

        assert ENV_ACCESS_LOG_HEADERS not in data


class TestForwardHeadersRow:
    """
    The forwarded-headers row renders always, comma-separated, and only in the
    settings ConfigMap: the autoscaler and the hook Job serve no requests.
    """

    def test_the_default_forwards_nothing(self):
        assert configmap()[ENV_FORWARD_HEADERS] == ""

    def test_an_empty_list_forwards_nothing(self):
        data = configmap(set_json=("observability.headers.forward=[]",))

        assert data[ENV_FORWARD_HEADERS] == ""

    def test_the_default_loads_an_empty_list(self, monkeypatch):
        use_as_environment(monkeypatch, configmap())

        assert Settings().forward_headers == []

    @pytest.mark.parametrize("surface", POD_SURFACES)
    def test_no_pod_gets_the_row(self, surface):
        env = surface_env(set_json=('observability.headers.forward=["x-request-id"]',))

        assert ENV_FORWARD_HEADERS not in env[surface]


class TestForwardHeadersRefusals:
    """
    A forward list the service could not read as the names it lists fails the
    render, naming the entry's index, never its value.
    """

    @staticmethod
    def _refusal(forward: str) -> str:
        return render_error(set_json=(f"observability.headers.forward={forward}",))

    def test_a_non_list_is_refused(self):
        error = self._refusal('"x-request-id"')

        assert "observability.headers.forward must be a list" in error

    def test_a_non_string_entry_is_refused(self):
        error = self._refusal('["x-request-id", 5]')

        assert (
            "observability.headers.forward[1] must be a request header name "
            "(a string)" in error
        )

    @pytest.mark.parametrize(
        "entry",
        [
            pytest.param("", id="blank"),
            pytest.param("   ", id="whitespace"),
            pytest.param("x-sentinel-a,x-sentinel-b", id="comma"),
        ],
    )
    def test_an_entry_that_is_not_one_name_is_refused(self, entry):
        error = self._refusal(json.dumps(["x-request-id", entry]))

        assert (
            "observability.headers.forward[1] must be one header name: it is "
            "empty or contains a comma" in error
        )

    def test_the_refusal_does_not_quote_the_entry(self):
        error = self._refusal(json.dumps(["x-sentinel-a,x-sentinel-b"]))

        assert "x-sentinel" not in error
