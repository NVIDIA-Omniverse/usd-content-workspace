# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import json
from pathlib import Path

import pytest
import requests

from discovery_conformance import rest_capabilities


@pytest.mark.parametrize("payload, expected", [
    ({"services": []}, "PASS"), ({}, "PASS"),
    ({"services": "wrong-type"}, "FAIL"),
    ({"services": [{"rest": [{"endpoints": [{"versions": [{}]}]}]}]}, "FAIL"),
])
def test_existing_openapi_contract(monkeypatch, payload, expected):
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(payload).encode()
    monkeypatch.setattr(rest_capabilities, "get", lambda *args, **kwargs: response)
    checks = rest_capabilities.check_rest_capabilities("https://example.test/prefix/v1beta/services")
    assert checks[0]["status"] == expected


def respond(monkeypatch, body, status=200, content_type="application/json"):
    response = requests.Response()
    response.status_code = status
    response.headers["Content-Type"] = content_type
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    monkeypatch.setattr(rest_capabilities, "get", lambda *args, **kwargs: response)
    checks = rest_capabilities.check_rest_capabilities("https://example.test/v1beta/services")
    return {item["id"]: item for item in checks}


def test_inventory_counts_services(monkeypatch):
    checks = respond(monkeypatch, {"services": [{"service_name": "a"}, {"service_name": "b"}]})
    assert checks["capabilities-rest.openapi"]["status"] == "PASS"
    assert checks["capabilities-rest.inventory"]["status"] == "PASS"
    assert "2 services" in checks["capabilities-rest.inventory"]["message"]


def test_missing_services_is_an_empty_inventory(monkeypatch):
    checks = respond(monkeypatch, {})
    assert checks["capabilities-rest.inventory"]["message"] == "Complete inventory: 0 services."


@pytest.mark.parametrize("status", [302, 404, 500])
def test_non_200_fails_contract_and_inventory(monkeypatch, status):
    checks = respond(monkeypatch, {"services": []}, status=status)
    assert checks["capabilities-rest.status"]["status"] == "FAIL"
    assert str(status) in checks["capabilities-rest.status"]["message"]
    assert checks["capabilities-rest.inventory"]["status"] == "FAIL"


@pytest.mark.parametrize("content_type", ["application/octet-stream", "text/plain"])
def test_undocumented_content_type_fails(monkeypatch, content_type):
    checks = respond(monkeypatch, {"services": []}, content_type=content_type)
    assert checks["capabilities-rest.openapi"]["status"] == "FAIL"
    assert checks["capabilities-rest.inventory"]["status"] == "FAIL"


def test_non_json_body_fails(monkeypatch):
    checks = respond(monkeypatch, b"<html>not json</html>")
    assert checks["capabilities-rest.openapi"]["status"] == "FAIL"


def test_unloadable_profile_is_inconclusive(monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("profile missing")
    monkeypatch.setattr(rest_capabilities.OpenAPI, "from_file_path", broken)
    checks = respond(monkeypatch, {"services": []})
    assert checks["capabilities-rest.openapi"]["status"] == "INCONCLUSIVE"
    assert checks["capabilities-rest.inventory"]["status"] == "INCONCLUSIVE"


def test_backend_failure_does_not_leak_details(monkeypatch):
    def fail(*args, **kwargs):
        raise requests.ConnectionError("sensitive request details")
    monkeypatch.setattr(rest_capabilities, "get", fail)
    checks = rest_capabilities.check_rest_capabilities("https://example.test/v1beta/services")
    assert [check["status"] for check in checks] == ["INCONCLUSIVE", "INCONCLUSIVE"]
    assert "sensitive" not in str(checks)


def test_bundled_spec_matches_repository():
    root = Path(__file__).resolve().parents[2]
    assert (root / "conformance/specs/capabilities_clean.openapi.yaml").read_bytes() == (root / "openapi/capabilities_clean.openapi.yaml").read_bytes()
