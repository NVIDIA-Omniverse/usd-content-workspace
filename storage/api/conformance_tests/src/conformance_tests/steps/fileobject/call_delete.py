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

from typing import Any

import grpc
import pytest
from pytest_bdd import (
    parsers,
    then,
    when,
)

from ..common_memory_steps import get_resource_address
from ..utils.etag_header import (
    etag_from_headers,
)
from ..utils.structured_api_call import structured_api_call


@when(parsers.parse("calling '{protocol}' delete with memorized '{memorized_name}' returns '{status_code}'"))
@then(parsers.parse("calling '{protocol}' delete with memorized '{memorized_name}' returns '{status_code}'"))
@when(parsers.parse("calling '{protocol}' delete on that address returns '{status_code}'"))
@then(parsers.parse("calling '{protocol}' delete on that address returns '{status_code}'"))
def calling_delete_returns_status_code(
    protocol,
    status_code,
    scenario_state,
    sapi_test_server_launch,
    memorized_name=None,
):
    scenario_state.last_response = _calling_delete_returns_status_code(
        protocol, status_code, get_resource_address(scenario_state, memorized_name), scenario_state
    )


@when(parsers.parse("calling '{protocol}' delete on that address with previous version returns '{status_code}'"))
def calling_delete_with_identity(protocol, status_code, scenario_state, sapi_test_server_launch):
    assert scenario_state.previous_version, "Make sure previous steps have generated a previous version identity!"
    scenario_state.last_response = _calling_delete_returns_status_code(
        protocol, status_code, scenario_state.resource_address, scenario_state, previous_version=scenario_state.previous_version
    )


def _calling_delete_returns_status_code(
    protocol, status_code, resource_address, scenario_state, previous_version=None, if_match_etag=None
) -> Any:
    def grpc_call():
        if previous_version:
            delete_request = scenario_state.sapi_test_client.fileobject_pb2(scenario_state.version_under_test["fileobject"]).DeleteRequest(
                resource_address=resource_address,
                previous_version=scenario_state.sapi_test_client.fileobject_common_pb2(
                    scenario_state.version_under_test["fileobject"]
                ).ResourceIdentity(encoded_identity=previous_version),
            )
        else:
            delete_request = scenario_state.sapi_test_client.fileobject_pb2(scenario_state.version_under_test["fileobject"]).DeleteRequest(
                resource_address=resource_address
            )
        if if_match_etag is not None:
            delete_request.if_match_etag = if_match_etag
        try:
            return scenario_state.sapi_test_client.fileobject_grpc_client(scenario_state.version_under_test["fileobject"]).Delete(
                delete_request
            )
        except grpc.RpcError as e:
            if e.code() == grpc.StatusCode.UNIMPLEMENTED and status_code != grpc.StatusCode.UNIMPLEMENTED:
                pytest.skip("Got unexpected UNIMPLEMENTED from service")
            raise  # Re-raise the exception so structured_api_call can handle it

    def rest_call():
        if previous_version:
            return scenario_state.sapi_test_client.rest_client().delete_data_object(
                resource_address,
                fileobject_version=scenario_state.version_under_test["fileobject"],
                params={"previous_version": scenario_state.previous_version},
            )
        else:
            # The v1beta2 conditional is a query parameter.
            params = {"if_match_etag": if_match_etag} if if_match_etag is not None else None
            return scenario_state.sapi_test_client.rest_client().delete_data_object(
                resource_address, fileobject_version=scenario_state.version_under_test["fileobject"], params=params
            )

    try:
        return structured_api_call(protocol, status_code, grpc_call=grpc_call, rest_call=rest_call)
    except grpc.RpcError as e:
        if e.code() == grpc.StatusCode.UNIMPLEMENTED:
            pytest.skip("Got unexpected UNIMPLEMENTED error from service calling delete, skipping test")
        raise
    except NotImplementedError:
        pytest.skip("Got unexpected NotImplementedError from service calling delete, skipping test")


def _etag_from_memorized_stat(scenario_state, memory_name: str) -> str:
    """Read the first-class etag out of a memorized stat response, on either transport."""
    response = scenario_state.memorized_responses[memory_name]
    headers = getattr(response, "headers", None)
    if headers is not None:
        return etag_from_headers(headers)
    return response.resource_info.etag


@when(
    parsers.parse(
        "calling '{protocol}' delete on memorized '{memory_name}' with the etag memorized as '{etag_alias}' returns '{status_code}'"
    )
)
@then(
    parsers.parse(
        "calling '{protocol}' delete on memorized '{memory_name}' with the etag memorized as '{etag_alias}' returns '{status_code}'"
    )
)
def calling_delete_with_memorized_if_match(protocol, memory_name, etag_alias, status_code, scenario_state, sapi_test_server_launch):
    scenario_state.last_response = _calling_delete_returns_status_code(
        protocol,
        status_code,
        get_resource_address(scenario_state, memory_name),
        scenario_state,
        if_match_etag=_etag_from_memorized_stat(scenario_state, etag_alias),
    )


@when(parsers.parse("calling '{protocol}' delete on memorized '{memory_name}' with if_match_etag '{etag}' returns '{status_code}'"))
@then(parsers.parse("calling '{protocol}' delete on memorized '{memory_name}' with if_match_etag '{etag}' returns '{status_code}'"))
def calling_delete_with_literal_if_match(protocol, memory_name, etag, status_code, scenario_state, sapi_test_server_launch):
    scenario_state.last_response = _calling_delete_returns_status_code(
        protocol, status_code, get_resource_address(scenario_state, memory_name), scenario_state, if_match_etag=etag
    )


@when(parsers.parse("calling '{protocol}' delete on memorized '{memory_name}' with an empty if_match_etag returns '{status_code}'"))
@then(parsers.parse("calling '{protocol}' delete on memorized '{memory_name}' with an empty if_match_etag returns '{status_code}'"))
def calling_delete_with_empty_if_match(protocol, memory_name, status_code, scenario_state, sapi_test_server_launch):
    """An explicitly empty conditional is malformed, not "unconditional" -- same contract as if_match_source_etag."""
    scenario_state.last_response = _calling_delete_returns_status_code(
        protocol, status_code, get_resource_address(scenario_state, memory_name), scenario_state, if_match_etag=""
    )
