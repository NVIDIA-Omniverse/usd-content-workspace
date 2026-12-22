# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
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

from pytest_bdd import (
    parsers,
    then,
    when,
)

from ..common_setup_steps import assert_etag_reported as _assert_etag_reported
from .call_stat import _call_stat_common


@when(parsers.parse("the result's items' size is '{expected_size:d}'"))
@then(parsers.parse("the result's items' size is '{expected_size:d}'"))
def check_result_items_size(expected_size, scenario_state):
    """Assert that Enumerate returned exactly the expected number of items."""
    assert hasattr(scenario_state.last_enumerate_response, "counter"), "Expected ListResultFixture"
    assert expected_size == scenario_state.last_enumerate_response.counter


@when(parsers.parse("the result's items' size is at least '{minimum_size:d}'"))
@then(parsers.parse("the result's items' size is at least '{minimum_size:d}'"))
def check_result_items_size_at_least(minimum_size, scenario_state):
    """Assert that Enumerate returned at least the expected number of items."""
    assert hasattr(scenario_state.last_enumerate_response, "counter"), "Expected ListResultFixture"
    assert minimum_size <= scenario_state.last_enumerate_response.counter


@then(parsers.parse("one of the items returned by Enumerate is called '{filename}' and has size '{size:d}'"))
def enumerate_one_of_the_items_and_size_check(filename: str, size: int, scenario_state):
    """Assert that Enumerate returned the named item with the expected size."""
    assert hasattr(scenario_state.last_enumerate_response, "counter"), "Expected ListResultFixture"
    assert isinstance(scenario_state.last_enumerate_response.value, list), "Expected ListResultFixture for Enumerate to be a list"
    entries = scenario_state.last_enumerate_response.value
    if len(entries) > 0 and not isinstance(entries[0], dict):
        assert any([entry.metadata.data_object_size == size and entry.resource_address.endswith(filename) for entry in entries])
    else:
        assert any([entry["metadata"]["data_object_size"] == size and entry["resource_address"].endswith(filename) for entry in entries])


@then(
    parsers.parse("all items returned by '{protocol}' Enumerate have valid resource addresses and Stat() on them returns '{status_code}'")
)
def verify_enumerate_returns_valid_addresses(protocol, status_code, scenario_state):
    """Assert that every enumerated resource address can be passed to Stat."""
    assert isinstance(scenario_state.last_enumerate_response.value, list), "Expected ListResultFixture for Enumerate to be a list"
    for entry in scenario_state.last_enumerate_response.value:
        if not isinstance(entry, dict):
            # GRPC result
            resource_address = entry.resource_address
        else:
            # REST result
            resource_address = entry["resource_address"]
        _call_stat_common(protocol, status_code, resource_address, scenario_state)


@then(parsers.parse("the number of returned enumerate entries is '{size:d}'"))
def the_number_of_entries_returns_check(size, scenario_state):
    """Assert the result count and legacy numeric filename convention."""
    assert hasattr(scenario_state.last_enumerate_response, "counter"), "Expected ListResultFixture"
    assert scenario_state.last_enumerate_response.counter == size

    if size > 0:
        # They come in any order, but make sure they are all there
        assert isinstance(scenario_state.last_enumerate_response.value, list), "Expected ListResultFixture for Enumerate to be a list"
        entries = scenario_state.last_enumerate_response.value
        if not isinstance(entries[0], dict):
            # gRPC - property access
            for i in range(size):
                assert any([entries[j].resource_address.endswith(str(i)) for j in range(len(entries))])
        else:
            # REST - dictionary access
            for i in range(size):
                assert any([entries[j]["resource_address"].endswith(str(i)) for j in range(len(entries))])


@then(parsers.parse("there is only '{size:d}' entry left at that address"))
def the_number_of_entries_left(size, scenario_state):
    """Assert the number of entries remaining after a mutation."""
    assert hasattr(scenario_state.last_enumerate_response, "counter"), "Expected ListResultFixture"
    assert scenario_state.last_enumerate_response.counter == size


@when("every item returned by Enumerate reports a strong etag")
@then("every item returned by Enumerate reports a strong etag")
def verify_enumerate_items_report_an_etag(scenario_state):
    """v1beta2 Enumerate reports each data object as a ResourceInfo, which always carries a strong etag.

    The versioned address -- where present -- extends the plain one rather than replacing it.
    """
    entries = scenario_state.last_enumerate_response.value
    assert isinstance(entries, list), "Expected ListResultFixture for Enumerate to be a list"
    assert entries, "Expected at least one item returned by a previous Enumerate call"
    resource_info = scenario_state.sapi_test_client.fileobject_common_pb2(scenario_state.version_under_test["fileobject"]).ResourceInfo
    for entry in entries:
        if isinstance(entry, resource_info):
            etag = entry.etag
            plain = entry.resource_address
            versioned = entry.versioned_resource_address if entry.HasField("versioned_resource_address") else None
        else:
            etag = entry.get("etag")
            plain = entry["resource_address"]
            versioned = entry.get("versioned_resource_address")
        _assert_etag_reported(etag, plain, "Enumerate")
        if versioned:
            assert versioned.startswith(plain), f"versioned address {versioned} must extend the plain address {plain}"
