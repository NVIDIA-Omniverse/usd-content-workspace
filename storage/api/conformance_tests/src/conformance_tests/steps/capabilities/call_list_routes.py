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

from pytest_bdd import (
    parsers,
    then,
    when,
)

from ..utils.route_patterns import compile_wildcard_pattern
from ..utils.structured_api_call import structured_api_call


@when(parsers.parse("calling '{protocol}' ListRoutes returns '{status_code}'"))
def calling_list_routes_returns_status_code(protocol, status_code, scenario_state):
    def grpc_call():
        return scenario_state.sapi_test_client.capabilities_grpc_client(scenario_state.version_under_test["capabilities"]).ListRoutes(
            scenario_state.sapi_test_client.capabilities_pb2(scenario_state.version_under_test["capabilities"]).ListRoutesRequest()
        )

    def rest_call():
        return scenario_state.sapi_test_client.rest_client().list_routes(
            capabilities_version=scenario_state.version_under_test["capabilities"]
        )

    scenario_state.last_response = structured_api_call(protocol, status_code, grpc_call=grpc_call, rest_call=rest_call)
    scenario_state.last_routes = _wildcard_patterns(protocol, scenario_state.last_response)


def _wildcard_patterns(protocol, response) -> list[str]:
    """Return the wildcard patterns of a ListRoutes response, failing on a route without one."""
    if protocol == "GRPC":
        routes = list(response.items)
        patterns = [route.wildcard_pattern for route in routes if route.WhichOneof("route_type") == "wildcard_pattern"]
    else:
        routes = response.json()["items"]
        patterns = [route["wildcard_pattern"] for route in routes if "wildcard_pattern" in route]
    assert len(patterns) == len(routes), f"Every route must carry a wildcard_pattern: {routes}"
    return patterns


@then("the routes returned by ListRoutes are valid wildcard patterns")
def routes_are_valid_wildcard_patterns(scenario_state):
    assert scenario_state.last_routes, "ListRoutes did not return any routes"
    for pattern in scenario_state.last_routes:
        compile_wildcard_pattern(pattern)


@then("that address is matched by a route returned by ListRoutes")
def that_address_is_matched_by_a_route(scenario_state):
    address = scenario_state.resource_address
    # Every route must be well-formed, not only the ones before the first match.
    compiled = [compile_wildcard_pattern(pattern) for pattern in scenario_state.last_routes]
    assert any(
        regex.match(address) for regex in compiled
    ), f"No route returned by ListRoutes matches {address!r}: {scenario_state.last_routes}"
