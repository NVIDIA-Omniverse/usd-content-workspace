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
"""Steps for the v1beta2 address+etag surface: Copy, Move, and if_match_etag on the read by address."""

import grpc
import pytest
import requests
from conformance_tests.steps.utils.address_assertions import (
    assert_plain_and_versioned_addresses,
)
from conformance_tests.steps.utils.etag_header import (
    ETAG_HEADER,
    assert_strong_etag,
    etag_from_headers,
)
from conformance_tests.steps.utils.structured_api_call import structured_api_call
from pytest_bdd import (
    parsers,
    then,
    when,
)

from ..common_memory_steps import get_resource_address
from ..utils.grpc_helpers import map_grpc_codes
from .call_read_from_address import grpc_read_by_address


def _memorized_address(scenario_state, name):
    return scenario_state.memorized_responses[name]


def _from_address_result_fields(protocol, response):
    """Return (resource_address, etag) from a v1beta2 Copy/Move response for either protocol.

    Both now report the destination through a ResourceInfo rather than a flat address+etag pair.
    """
    if protocol == "GRPC":
        return response.resource_info.resource_address, response.resource_info.etag
    body = response.json()
    info = body.get("resource_info") or {}
    return info.get("resource_address", ""), info.get("etag", "")


def _from_address_result_addresses(protocol, response):
    """Return (plain, versioned_or_None) from a v1beta2 Copy/Move response's ResourceInfo."""
    if protocol == "GRPC":
        info = response.resource_info
        return info.resource_address, (info.versioned_resource_address if info.HasField("versioned_resource_address") else None)
    info = response.json().get("resource_info") or {}
    return info.get("resource_address", ""), info.get("versioned_resource_address")


def _resolve_if_match_source_etag(protocol, source_address, scenario_state):
    """Stat the source and return its current etag, so the v1beta2 Copy/Move can pin the live source.

    if_match_source_etag is optional. Happy-path steps pin to the source's current etag; dedicated steps pass an
    empty or stale etag to exercise the INVALID_ARGUMENT / FAILED_PRECONDITION paths.
    """
    fov = scenario_state.version_under_test["fileobject"]
    if protocol == "GRPC":
        pb2 = scenario_state.sapi_test_client.fileobject_pb2(fov)
        response = scenario_state.sapi_test_client.fileobject_grpc_client(fov).Stat(pb2.StatRequest(resource_address=source_address))
        return response.resource_info.etag
    response = scenario_state.sapi_test_client.rest_client().stat_data_object(source_address, fileobject_version=fov)
    return etag_from_headers(response.headers)


# Distinct from None (which means "look up the source's real etag") and from "" (an explicitly empty
# value, which is a caller error). OMIT_IF_MATCH_SOURCE_ETAG leaves the optional field off the request entirely.
OMIT_IF_MATCH_SOURCE_ETAG = object()


def _source_etag_to_send(protocol, source_address, if_match_source_etag, scenario_state):
    """Return (omit, value) for if_match_source_etag.

    An explicit value (including "", the malformed-request case) is sent as given; None pins the source's
    current etag.
    """
    if if_match_source_etag is OMIT_IF_MATCH_SOURCE_ETAG:
        return True, None
    if if_match_source_etag is not None:
        return False, if_match_source_etag
    current = _resolve_if_match_source_etag(protocol, source_address, scenario_state)
    assert_strong_etag(current, f"Stat for {source_address}")
    return False, current


def _do_copy_from_address(
    protocol, source, destination, return_value, scenario_state, if_match_etag=None, if_match_source_etag=None, fail_if_exists=None
):
    src = _memorized_address(scenario_state, source)
    dst = _memorized_address(scenario_state, destination)
    fov = scenario_state.version_under_test["fileobject"]
    omit_if_match_source_etag, resolved_if_match_source_etag = _source_etag_to_send(protocol, src, if_match_source_etag, scenario_state)

    def grpc_call():
        pb2 = scenario_state.sapi_test_client.fileobject_pb2(fov)
        kwargs = {"source_resource_address": src, "destination_resource_address": dst}
        if not omit_if_match_source_etag:
            kwargs["if_match_source_etag"] = resolved_if_match_source_etag
        if if_match_etag is not None:
            kwargs["if_match_destination_etag"] = if_match_etag
        if fail_if_exists is not None:
            kwargs["fail_if_exists"] = fail_if_exists
        return scenario_state.sapi_test_client.fileobject_grpc_client(fov).Copy(pb2.CopyRequest(**kwargs))

    def rest_call():
        return scenario_state.sapi_test_client.rest_client().copy_from_address(
            src,
            dst,
            fov,
            if_match_source_etag=None if omit_if_match_source_etag else resolved_if_match_source_etag,
            if_match_destination_etag=if_match_etag,
            fail_if_exists=fail_if_exists,
        )

    scenario_state.last_response = structured_api_call(protocol, return_value, grpc_call=grpc_call, rest_call=rest_call)


@then(parsers.parse("calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' returns '{return_value}'"))
@when(parsers.parse("calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' returns '{return_value}'"))
def call_copy_from_address(protocol, source, destination, return_value, scenario_state, sapi_test_server_launch):
    _do_copy_from_address(protocol, source, destination, return_value, scenario_state)


@then(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' with if_match_etag memorized '{etag_alias}' returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' with if_match_etag memorized '{etag_alias}' returns '{return_value}'"
    )
)
def call_copy_from_address_if_match_memorized(
    protocol, source, destination, etag_alias, return_value, scenario_state, sapi_test_server_launch
):
    _do_copy_from_address(
        protocol, source, destination, return_value, scenario_state, if_match_etag=scenario_state.memorized_responses[etag_alias]
    )


@then(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' with if_match_etag '{etag}' returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' with if_match_etag '{etag}' returns '{return_value}'"
    )
)
def call_copy_from_address_if_match_literal(protocol, source, destination, etag, return_value, scenario_state, sapi_test_server_launch):
    _do_copy_from_address(protocol, source, destination, return_value, scenario_state, if_match_etag=etag)


@then(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' with if_match_source_etag '{if_match_source_etag}' returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' with if_match_source_etag '{if_match_source_etag}' returns '{return_value}'"
    )
)
def call_copy_from_address_if_match_source_etag_literal(
    protocol, source, destination, if_match_source_etag, return_value, scenario_state, sapi_test_server_launch
):
    _do_copy_from_address(protocol, source, destination, return_value, scenario_state, if_match_source_etag=if_match_source_etag)


@then(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' with an empty if_match_source_etag returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' with an empty if_match_source_etag returns '{return_value}'"
    )
)
def call_copy_from_address_empty_if_match_source_etag(protocol, source, destination, return_value, scenario_state, sapi_test_server_launch):
    _do_copy_from_address(protocol, source, destination, return_value, scenario_state, if_match_source_etag="")


def _do_move_from_address(
    protocol, source, destination, return_value, scenario_state, if_match_source_etag=None, destination_if_match=None, fail_if_exists=None
):
    src = _memorized_address(scenario_state, source)
    dst = _memorized_address(scenario_state, destination)
    fov = scenario_state.version_under_test["fileobject"]
    omit_if_match_source_etag, resolved_if_match_source_etag = _source_etag_to_send(protocol, src, if_match_source_etag, scenario_state)

    def grpc_call():
        pb2 = scenario_state.sapi_test_client.fileobject_pb2(fov)
        kwargs = {"source_resource_address": src, "destination_resource_address": dst}
        if not omit_if_match_source_etag:
            kwargs["if_match_source_etag"] = resolved_if_match_source_etag
        if destination_if_match is not None:
            kwargs["if_match_destination_etag"] = destination_if_match
        if fail_if_exists is not None:
            kwargs["fail_if_exists"] = fail_if_exists
        return scenario_state.sapi_test_client.fileobject_grpc_client(fov).Move(pb2.MoveRequest(**kwargs))

    def rest_call():
        return scenario_state.sapi_test_client.rest_client().move_from_address(
            src,
            dst,
            fov,
            if_match_source_etag=None if omit_if_match_source_etag else resolved_if_match_source_etag,
            if_match_destination_etag=destination_if_match,
            fail_if_exists=fail_if_exists,
        )

    scenario_state.last_response = structured_api_call(protocol, return_value, grpc_call=grpc_call, rest_call=rest_call)


@then(parsers.parse("calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' returns '{return_value}'"))
@when(parsers.parse("calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' returns '{return_value}'"))
def call_move_from_address(protocol, source, destination, return_value, scenario_state, sapi_test_server_launch):
    _do_move_from_address(protocol, source, destination, return_value, scenario_state)


@then(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' with if_match_source_etag '{etag}' returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' with if_match_source_etag '{etag}' returns '{return_value}'"
    )
)
def call_move_from_address_if_match_source_etag_literal(
    protocol, source, destination, etag, return_value, scenario_state, sapi_test_server_launch
):
    _do_move_from_address(protocol, source, destination, return_value, scenario_state, if_match_source_etag=etag)


@then(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' with an empty if_match_source_etag returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' with an empty if_match_source_etag returns '{return_value}'"
    )
)
def call_move_from_address_empty_if_match_source_etag(protocol, source, destination, return_value, scenario_state, sapi_test_server_launch):
    _do_move_from_address(protocol, source, destination, return_value, scenario_state, if_match_source_etag="")


@then(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' with destination if_match_etag memorized '{etag_alias}' returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' with destination if_match_etag memorized '{etag_alias}' returns '{return_value}'"
    )
)
def call_move_from_address_destination_if_match_memorized(
    protocol, source, destination, etag_alias, return_value, scenario_state, sapi_test_server_launch
):
    _do_move_from_address(
        protocol, source, destination, return_value, scenario_state, destination_if_match=scenario_state.memorized_responses[etag_alias]
    )


@then(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' with destination if_match_etag '{etag}' returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' with destination if_match_etag '{etag}' returns '{return_value}'"
    )
)
def call_move_from_address_destination_if_match_literal(
    protocol, source, destination, etag, return_value, scenario_state, sapi_test_server_launch
):
    _do_move_from_address(protocol, source, destination, return_value, scenario_state, destination_if_match=etag)


@then(parsers.parse("the '{protocol}' from-address result has a resource address and a strong etag"))
def verify_from_address_result(protocol, scenario_state):
    """The v1beta2 ResourceInfo always carries the resource address and a strong etag."""
    resource_address, etag = _from_address_result_fields(protocol, scenario_state.last_response)
    assert resource_address, "expected a non-empty resource_address on the from-address result"
    assert_strong_etag(etag, "the from-address result")


@then(parsers.parse("the '{protocol}' from-address result separates the plain and versioned resource addresses"))
def verify_from_address_result_addresses(protocol, scenario_state):
    """A write that creates a version must report where to write next, not the instance it just made.

    The v1beta2 Copy and Move both create a destination version, so their ResourceInfo is the
    natural place to return the versioned URL in resource_address; it must carry the plain address instead.
    """
    plain, versioned = _from_address_result_addresses(protocol, scenario_state.last_response)
    assert_plain_and_versioned_addresses(plain, versioned, "the from-address result")


@when(parsers.parse("memorizing the '{protocol}' from-address result etag as '{alias}'"))
@when(parsers.parse("memorizing the '{protocol}' stat result etag as '{alias}'"))
def memorize_from_address_etag(protocol, alias, scenario_state):
    response = scenario_state.last_response
    if protocol == "REST" and ETAG_HEADER in response.headers:
        # Stat reports the etag in the ETag header; the from-address results carry it in the ResourceInfo body.
        etag = etag_from_headers(response.headers)
    else:
        _, etag = _from_address_result_fields(protocol, response)
    assert_strong_etag(etag, "the memorized result")
    scenario_state.memorized_responses[alias] = etag


@then(
    parsers.parse(
        "calling '{protocol}' ReadFromAddress on memorized '{address}' with if_match_etag memorized '{etag_alias}' returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' ReadFromAddress on memorized '{address}' with if_match_etag memorized '{etag_alias}' returns '{return_value}'"
    )
)
def read_from_address_with_if_match(protocol, address, etag_alias, return_value, scenario_state, sapi_test_server_launch):
    _read_from_address_with_if_match(protocol, address, scenario_state.memorized_responses[etag_alias], return_value, scenario_state)


@then(parsers.parse("calling '{protocol}' ReadFromAddress on memorized '{address}' with if_match_etag '{etag}' returns '{return_value}'"))
@when(parsers.parse("calling '{protocol}' ReadFromAddress on memorized '{address}' with if_match_etag '{etag}' returns '{return_value}'"))
def read_from_address_with_literal_if_match(protocol, address, etag, return_value, scenario_state, sapi_test_server_launch):
    _read_from_address_with_if_match(protocol, address, etag, return_value, scenario_state)


@then(parsers.parse("calling '{protocol}' ReadFromAddress on memorized '{address}' with an empty if_match_etag returns '{return_value}'"))
@when(parsers.parse("calling '{protocol}' ReadFromAddress on memorized '{address}' with an empty if_match_etag returns '{return_value}'"))
def read_from_address_with_empty_if_match(protocol, address, return_value, scenario_state, sapi_test_server_launch):
    """An explicitly empty conditional is malformed, not "unconditional" -- same contract as if_match_source_etag."""
    _read_from_address_with_if_match(protocol, address, "", return_value, scenario_state)


def _read_from_address_with_if_match(protocol, address, if_match_etag, return_value, scenario_state):
    resource_address = get_resource_address(scenario_state, address)
    fov = scenario_state.version_under_test["fileobject"]

    if protocol == "GRPC":
        responses = grpc_read_by_address(scenario_state, resource_address=resource_address, if_match_etag=if_match_etag)
        if return_value == "OK":
            first = next(responses)
            assert first.HasField("resource_info")
            scenario_state.last_response = first
        else:
            with pytest.raises(grpc.RpcError) as exc_info:
                next(responses)
            assert exc_info.value.code() == map_grpc_codes(return_value)
    else:
        response = scenario_state.sapi_test_client.rest_client().read_data_object_by_address(
            resource_address, fileobject_version=fov, params={"if_match_etag": if_match_etag}
        )
        assert response.status_code == int(return_value), f"expected {return_value}, got {response.status_code}"
        scenario_state.last_response = response


def _addresses_from_last_stat(protocol, scenario_state):
    """Return (plain_address, versioned_address_or_None) from the last stat response.

    gRPC reads the ResourceInfo fields; REST reads the two address headers. The pair is the same
    contract on both transports: the plain address is what a later write/delete/move takes, and the
    versioned one names the exact instance where the backend has versions.
    """
    response = scenario_state.last_response
    if protocol == "GRPC":
        info = response.resource_info
        versioned = info.versioned_resource_address if info.HasField("versioned_resource_address") else None
        return info.resource_address, versioned
    headers = response.headers
    return (
        headers.get("x-nvidia-omniverse-storage-resource-address"),
        headers.get("x-nvidia-omniverse-storage-versioned-resource-address"),
    )


@when(parsers.parse("memorizing the '{protocol}' stat result versioned resource address as '{alias}'"))
def memorize_stat_versioned_address(protocol, alias, scenario_state):
    """Record the versioned address of the instance the last stat described: the recorded reference to read later."""
    _, versioned = _addresses_from_last_stat(protocol, scenario_state)
    assert versioned, "expected the stat result to report a versioned resource address on storage that retains versions"
    scenario_state.memorized_responses[alias] = versioned


@then(parsers.parse("the '{protocol}' stat result separates the plain and versioned resource addresses"))
@then(parsers.parse("the '{protocol}' result separates the plain and versioned resource addresses"))
def stat_result_separates_addresses(protocol, scenario_state, sapi_test_server_launch):
    """Same check for any response that carries a ResourceInfo (gRPC) or the address headers (REST).

    A pinned ReadFromAddress reaches the service with a versioned address, so it is the other place
    besides stat where an implementation can leak the versioned form into resource_address.
    """
    plain, versioned = _addresses_from_last_stat(protocol, scenario_state)
    assert_plain_and_versioned_addresses(plain, versioned, "the result")


@then(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' without an if_match_source_etag returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' without an if_match_source_etag returns '{return_value}'"
    )
)
def call_copy_from_address_omitting_if_match_source_etag(
    protocol, source, destination, return_value, scenario_state, sapi_test_server_launch
):
    _do_copy_from_address(protocol, source, destination, return_value, scenario_state, if_match_source_etag=OMIT_IF_MATCH_SOURCE_ETAG)


@then(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' without an if_match_source_etag returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' without an if_match_source_etag returns '{return_value}'"
    )
)
def call_move_from_address_omitting_if_match_source_etag(
    protocol, source, destination, return_value, scenario_state, sapi_test_server_launch
):
    _do_move_from_address(protocol, source, destination, return_value, scenario_state, if_match_source_etag=OMIT_IF_MATCH_SOURCE_ETAG)


@then(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' with both if_match_destination_etag '{etag}' and fail_if_exists returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Copy of memorized '{source}' to memorized '{destination}' with both if_match_destination_etag '{etag}' and fail_if_exists returns '{return_value}'"
    )
)
def call_copy_from_address_etag_and_fail_if_exists(
    protocol, source, destination, etag, return_value, scenario_state, sapi_test_server_launch
):
    _do_copy_from_address(protocol, source, destination, return_value, scenario_state, if_match_etag=etag, fail_if_exists=True)


@then(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' with both if_match_destination_etag '{etag}' and fail_if_exists returns '{return_value}'"
    )
)
@when(
    parsers.parse(
        "calling '{protocol}' Move of memorized '{source}' to memorized '{destination}' with both if_match_destination_etag '{etag}' and fail_if_exists returns '{return_value}'"
    )
)
def call_move_from_address_etag_and_fail_if_exists(
    protocol, source, destination, etag, return_value, scenario_state, sapi_test_server_launch
):
    _do_move_from_address(protocol, source, destination, return_value, scenario_state, destination_if_match=etag, fail_if_exists=True)
