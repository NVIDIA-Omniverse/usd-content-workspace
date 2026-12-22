# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
What the OpenAPI document says about the REST routes: the reconnect-token
carriers, the 422 response, the update body and the operationIds, in the
generated spec and in the checked-in ``openapi.yaml``, which must match the
generated spec as a whole.
"""

import re
from collections import Counter
from pathlib import Path

import pytest
import yaml

from app.lib.observability.access_log_hooks import PUBLISHED_OPERATIONS
from app.lib.queue_ids import (
    RECONNECT_TOKEN_MAX_LENGTH,
    RECONNECT_TOKEN_PATTERN,
)
from app.rest.rest_server import rest_server
from tests.app.rest.routes.rest_calls import (
    DURABLE_QUEUE_PATH,
    DURABLE_STREAM_PATH,
    HEALTH_PATH,
    METRICS_PATH,
    NON_DURABLE_STREAM_PATH,
)

# The five operations whose OpenAPI 422 is declared by hand, through
# ``validation_error_response``. Each replaces the generic "Validation
# Error" response FastAPI would have generated.
VALIDATION_ERROR_OPERATIONS = {
    "stream_durable": (DURABLE_STREAM_PATH, "get"),
    "stream_non_durable": (NON_DURABLE_STREAM_PATH, "get"),
    "create_queue": (DURABLE_QUEUE_PATH, "post"),
    "delete_queue": (DURABLE_QUEUE_PATH, "delete"),
    "update_queue": (DURABLE_QUEUE_PATH, "patch"),
}


# The two carriers as the GENERATED SPEC names them. The header's spec name
# is its lowercase wire spelling, which is also the ``detail[0].loc`` the
# behavioural tests in ``test_request_validation`` assert -- so the documented
# name and the name a client is told it got wrong are the same string.
RECONNECT_TOKEN_PARAMETERS = {
    "query": ("reconnect_token", "query"),
    "last-event-id-header": ("last-event-id", "header"),
}


def _stream_parameters(spec):
    """The non-durable stream operation's parameters, keyed by spec name."""
    parameters = spec["paths"][NON_DURABLE_STREAM_PATH]["get"]["parameters"]
    return {parameter["name"]: parameter for parameter in parameters}


def _schema_constraint(parameter, key):
    """
    Pull a constraint off a parameter's schema.

    The query carrier is ``str | None``, which FastAPI renders as an ``anyOf``
    of the string option and a null option, so its constraint lives on the
    string branch. The ``Last-Event-ID`` header is a plain ``str`` with a
    ``None`` default (the api-governance OWASP ``no-numeric-ids`` rule needs
    an explicit top-level ``type`` on any ``*-id`` parameter), so its
    constraint sits at the top level. Returned as a list so a constraint that
    went missing and one duplicated onto both branches fail differently.
    """
    schema = parameter["schema"]
    options = schema["anyOf"] if "anyOf" in schema else [schema]
    return [option[key] for option in options if key in option]


class TestReconnectTokenCarriersAreDocumented:
    """
    Both carriers reach the generated spec, declaring the SAME constraint,
    and only one of them is deprecated.

    The query parameter is deprecated because a query string is recorded
    verbatim by proxies, gateways, and access logs along the whole path of
    the request, and this token is the queue's identifier -- so carrying it
    there spreads it to places that do not need it. The header never appears
    in a URL, which is why it is the carrier the deprecation steers clients
    to, and why it must NOT be marked deprecated alongside the parameter it
    replaces.

    Read off ``rest_server.openapi()`` rather than the route signature,
    because the spec is where a client author and a code generator actually
    look: a constraint or a deprecation that never left the source steers
    nobody. That the header is published at all is half the contract -- a
    deprecation pointing at an undocumented replacement leaves a client with
    nothing to migrate to.
    """

    @pytest.mark.parametrize(
        "name, location",
        RECONNECT_TOKEN_PARAMETERS.values(),
        ids=list(RECONNECT_TOKEN_PARAMETERS),
    )
    def test_the_carrier_is_published(self, name, location):
        # Guards every assertion below: a parameter absent from the spec
        # would make the constraint lookups error rather than fail, and an
        # absent HEADER is the specific regression this pins.
        assert name in _stream_parameters(rest_server.openapi())

    @pytest.mark.parametrize(
        "name, location",
        RECONNECT_TOKEN_PARAMETERS.values(),
        ids=list(RECONNECT_TOKEN_PARAMETERS),
    )
    def test_the_carrier_is_published_on_the_right_part_of_the_request(
        self, name, location
    ):
        # A header published as a query parameter would document a way in
        # that does not exist, and hide the one that does.
        assert _stream_parameters(rest_server.openapi())[name]["in"] == location

    @pytest.mark.parametrize(
        "name, location",
        RECONNECT_TOKEN_PARAMETERS.values(),
        ids=list(RECONNECT_TOKEN_PARAMETERS),
    )
    def test_the_carrier_publishes_the_shared_pattern(self, name, location):
        # The declarative half of the enforcement, as a client sees it: the
        # same string the gRPC validator matches against.
        parameter = _stream_parameters(rest_server.openapi())[name]

        assert _schema_constraint(parameter, "pattern") == [RECONNECT_TOKEN_PATTERN]

    @pytest.mark.parametrize(
        "name, location",
        RECONNECT_TOKEN_PARAMETERS.values(),
        ids=list(RECONNECT_TOKEN_PARAMETERS),
    )
    def test_the_carrier_publishes_the_length_bound(self, name, location):
        # The pattern carries the bound too, but a generated client that
        # only reads ``maxLength`` must not have lost it.
        parameter = _stream_parameters(rest_server.openapi())[name]

        assert _schema_constraint(parameter, "maxLength") == [
            RECONNECT_TOKEN_MAX_LENGTH
        ]

    def test_the_two_carriers_publish_the_same_pattern(self):
        # The property that matters more than either value: a client can
        # switch carriers without the service changing its mind about the
        # token. Asserted as "the two agree", so it stays true if the
        # pattern changes and both carriers follow it.
        parameters = _stream_parameters(rest_server.openapi())

        assert _schema_constraint(
            parameters["reconnect_token"], "pattern"
        ) == _schema_constraint(parameters["last-event-id"], "pattern")

    def test_the_query_parameter_is_documented_as_deprecated(self):
        assert _stream_parameters(rest_server.openapi())["reconnect_token"][
            "deprecated"
        ]

    def test_the_header_is_not_documented_as_deprecated(self):
        # It is the carrier the deprecation steers clients TO. Marking it
        # too would tell a client that both ways in are going away.
        assert not _stream_parameters(rest_server.openapi())["last-event-id"].get(
            "deprecated"
        )

    def test_no_other_parameter_on_the_route_is_deprecated(self):
        # Nothing else was swept up: the deprecation names one carrier, not
        # the endpoint.
        parameters = _stream_parameters(rest_server.openapi())

        deprecated = [
            name
            for name, parameter in parameters.items()
            if parameter.get("deprecated")
        ]
        assert deprecated == ["reconnect_token"]


class TestTheGeneratedOpenApiFileCarriesBothCarriers:
    """
    The checked-in ``openapi.yaml`` is the artifact clients are handed, and
    it is generated -- so it is only as current as the last regeneration.

    ``rest_server.openapi()`` is built from the live route objects and
    always agrees with the source by construction; the file does not. A
    route change shipped without ``uv run generate_openapi_yaml`` leaves
    every assertion above passing while the document customers read still
    describes the old surface. That is exactly how a carrier can be missing
    from the published spec without anything failing.
    """

    @staticmethod
    def _parameters():
        openapi_path = Path(__file__).parents[4] / "openapi.yaml"
        return _stream_parameters(yaml.safe_load(openapi_path.read_text()))

    @pytest.mark.parametrize(
        "name, location",
        RECONNECT_TOKEN_PARAMETERS.values(),
        ids=list(RECONNECT_TOKEN_PARAMETERS),
    )
    def test_the_carrier_is_in_the_published_document(self, name, location):
        assert name in self._parameters()

    @pytest.mark.parametrize(
        "name, location",
        RECONNECT_TOKEN_PARAMETERS.values(),
        ids=list(RECONNECT_TOKEN_PARAMETERS),
    )
    def test_the_published_carrier_matches_the_live_spec(self, name, location):
        # Compared whole rather than field by field: any drift between the
        # file and the routes -- a constraint, the deprecation, the
        # description -- is a stale regeneration, and they all mislead a
        # client the same way.
        live = _stream_parameters(rest_server.openapi())[name]

        assert self._parameters()[name] == live

    def test_the_endpoint_itself_is_not_deprecated(self):
        # Deprecating the parameter must not read as deprecating the
        # stream: the endpoint is how a client consumes non-durable events.
        operation = rest_server.openapi()["paths"][NON_DURABLE_STREAM_PATH]["get"]

        assert not operation.get("deprecated")


class TestValidationErrorIsDocumented:
    """
    The 422 a client can actually receive is the documented one, and it
    still carries a body a generated client can parse.

    The hand-written descriptions name the field that failed, which is the
    reason they replace FastAPI's generic "Validation Error". Replacing a
    generated response is easy to do by dropping its ``content`` along the
    way, which would leave the spec saying a 422 happens without saying
    what comes back -- so the ``$ref`` is pinned separately from the
    status.
    """

    @pytest.mark.parametrize(
        "operation",
        VALIDATION_ERROR_OPERATIONS.values(),
        ids=list(VALIDATION_ERROR_OPERATIONS),
    )
    def test_operation_documents_a_422(self, operation):
        path, method = operation
        responses = rest_server.openapi()["paths"][path][method]["responses"]

        assert "422" in responses

    @pytest.mark.parametrize(
        "operation",
        VALIDATION_ERROR_OPERATIONS.values(),
        ids=list(VALIDATION_ERROR_OPERATIONS),
    )
    def test_the_documented_422_carries_the_validation_error_body(self, operation):
        path, method = operation
        response = rest_server.openapi()["paths"][path][method]["responses"]["422"]

        assert response["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/HTTPValidationError"
        }

    def test_the_validation_error_schema_is_published(self):
        # The ``$ref`` above is only useful if the target is in the spec.
        assert "HTTPValidationError" in rest_server.openapi()["components"]["schemas"]


def _published_openapi() -> dict:
    """The checked-in, generated ``openapi.yaml``."""
    return yaml.safe_load((Path(__file__).parents[4] / "openapi.yaml").read_text())


def _update_request_schema(spec: dict) -> dict:
    return spec["components"]["schemas"]["UpdateDurableQueueRequest"]


class TestUpdateDurableQueueRequestSchema:
    """
    The PATCH /queues/durable body as the spec publishes it. The schema is
    static while the rules depend on the deployment's RabbitMQ management API
    switch, so it states only what holds in both modes: neither list is
    bounded below, ``current_filter_groups`` is optional and not deprecated
    (a deployment without the management API requires it, which its model
    validator enforces), and both lists hold at most 100 groups.
    """

    def test_current_filter_groups_is_not_required(self):
        schema = _update_request_schema(rest_server.openapi())

        assert "current_filter_groups" not in schema["required"]

    def test_new_filter_groups_is_still_required(self):
        schema = _update_request_schema(rest_server.openapi())

        assert "new_filter_groups" in schema["required"]

    def test_current_filter_groups_is_not_deprecated(self):
        # The default mode needs it, so a generated client must not be told
        # to drop it.
        schema = _update_request_schema(rest_server.openapi())

        assert "deprecated" not in schema["properties"]["current_filter_groups"]

    def test_current_filter_groups_holds_at_most_a_hundred_groups(self):
        schema = _update_request_schema(rest_server.openapi())

        assert schema["properties"]["current_filter_groups"]["maxItems"] == 100

    def test_new_filter_groups_is_not_deprecated(self):
        schema = _update_request_schema(rest_server.openapi())

        assert not schema["properties"]["new_filter_groups"].get("deprecated")

    def test_new_filter_groups_has_no_lower_bound(self):
        # An empty set is refused only with the management API on, which the
        # static schema cannot say; its description says it instead.
        schema = _update_request_schema(rest_server.openapi())

        assert "minItems" not in schema["properties"]["new_filter_groups"]

    def test_new_filter_groups_holds_at_most_a_hundred_groups(self):
        schema = _update_request_schema(rest_server.openapi())

        assert schema["properties"]["new_filter_groups"]["maxItems"] == 100

    def test_the_published_schema_matches_the_live_spec(self):
        # Compared whole: the checked-in file is generated, so any drift from
        # the model -- a flag, a bound, a description -- is a missed
        # `uv run generate_openapi_yaml`.
        assert _update_request_schema(_published_openapi()) == (
            _update_request_schema(rest_server.openapi())
        )

    def test_the_published_operation_matches_the_live_spec(self):
        # The operation carries the behavior a client reads in each mode of
        # the management API switch: the client-record diff and its required
        # current_filter_groups, the replacement semantics, the 422s and the
        # retryable 500.
        published = _published_openapi()["paths"][DURABLE_QUEUE_PATH]["patch"]

        assert published == rest_server.openapi()["paths"][DURABLE_QUEUE_PATH]["patch"]


# The operationId of each documented operation, by path and method. A business
# operation's id is the name its access records report; an infrastructure
# route's id names no operation.
BUSINESS_OPERATION_IDS = {
    (NON_DURABLE_STREAM_PATH, "get"): "consume_non_durable_events",
    (DURABLE_STREAM_PATH, "get"): "consume_durable_events",
    (DURABLE_QUEUE_PATH, "post"): "create_durable_queue",
    (DURABLE_QUEUE_PATH, "delete"): "delete_durable_queue",
    (DURABLE_QUEUE_PATH, "patch"): "update_durable_queue",
}
INFRASTRUCTURE_OPERATION_IDS = {
    (HEALTH_PATH, "get"): "health_check",
    (METRICS_PATH, "get"): "channel_pool_metrics",
}
OPERATION_IDS = BUSINESS_OPERATION_IDS | INFRASTRUCTURE_OPERATION_IDS

# The form every operationId takes: snake_case, which is within the URL-safe
# characters the api-governance lint allows.
SNAKE_CASE = re.compile(r"^[a-z][a-z0-9_]*$")

# The two documents an operationId must be valid in, each built on demand.
DOCUMENTS = {"live": rest_server.openapi, "published": _published_openapi}

HTTP_METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def _operations(spec: dict) -> dict:
    """Each operation in a document, by path and method."""
    return {
        (path, method): operation
        for path, item in spec["paths"].items()
        for method, operation in item.items()
        if method in HTTP_METHODS
    }


def _operation_ids(spec: dict) -> list:
    """Every operationId in a document, duplicates kept."""
    return [operation["operationId"] for operation in _operations(spec).values()]


class TestOperationIds:
    """
    Each operation's operationId is the operation name its access records
    report, so a client reading the document and an operator reading the
    records see the same name. The two infrastructure routes have short,
    stable ids of their own, which name no operation.
    """

    @pytest.mark.parametrize(
        "operation", list(OPERATION_IDS), ids=list(OPERATION_IDS.values())
    )
    def test_the_operation_declares_its_id(self, operation):
        path, method = operation
        spec = rest_server.openapi()

        assert spec["paths"][path][method]["operationId"] == OPERATION_IDS[operation]

    def test_every_documented_operation_has_a_pinned_id(self):
        # A new route must join the table above, so its id is decided rather
        # than whatever the decorator happened to say.
        assert set(_operations(rest_server.openapi())) == set(OPERATION_IDS)

    @pytest.mark.parametrize("operation_id", BUSINESS_OPERATION_IDS.values())
    def test_a_business_operation_id_is_a_published_operation_name(self, operation_id):
        assert operation_id in PUBLISHED_OPERATIONS


@pytest.mark.parametrize("document", DOCUMENTS.values(), ids=list(DOCUMENTS))
class TestOperationIdsAreValid:
    """
    The router is mounted under both ``/api/v1`` and ``/api/v1beta``, and
    both mounts share each route's operation_id. Only the ``/api/v1beta``
    copies are documented, so every operationId appears once; documenting the
    ``/api/v1`` copies too would repeat each one, which makes the document
    invalid. Checked in the live spec and in the checked-in file alike.
    """

    def test_every_operation_id_is_unique(self, document):
        counts = Counter(_operation_ids(document()))

        assert [id_ for id_, count in counts.items() if count > 1] == []

    def test_no_api_v1_path_is_documented(self, document):
        paths = document()["paths"]

        assert [path for path in paths if path.startswith("/api/v1/")] == []

    def test_every_operation_id_is_snake_case(self, document):
        ids = _operation_ids(document())

        assert [id_ for id_ in ids if not SNAKE_CASE.match(id_)] == []


class TestThePublishedDocumentMatchesTheLiveSpec:
    """
    ``openapi.yaml`` is generated by ``uv run generate_openapi_yaml``, so any
    difference from the live spec, an operationId included, is a missed
    regeneration. The narrower file-against-spec comparisons elsewhere in this
    file overlap this check on purpose: where a whole-document diff is noisy,
    they name the exact carrier, schema or operation that drifted.
    """

    def test_the_published_document_matches_the_live_spec(self):
        assert _published_openapi() == rest_server.openapi()
