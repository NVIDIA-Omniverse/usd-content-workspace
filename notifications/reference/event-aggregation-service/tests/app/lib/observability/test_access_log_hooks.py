# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the access-log hooks that both servers return.

The extractors are reached the way notification-common reaches them: through
`ACCESS_LOG_HOOKS.params_extractors`, keyed by the reported operation name, with
a `ParamsInput` built as each transport builds it, the request message on gRPC
and the request body bytes on REST. One table drives the four entry points
(REST and gRPC, single and batch publish), so a rule that holds on one
transport but not the other fails a row.

The hooks' published operations are checked against the operations the
service actually serves, and against notification-common's startup check of
the operation filter. Each recorded REST route's OpenAPI operationId is checked
against the operation name its records report.

The records notification-common writes from these params, with access records
on, are pinned end to end by the modules in
tests/integration_tests/access_records/.
"""

import json
import re
from typing import Any, Callable, NamedTuple

import pytest
from fastapi.routing import iter_route_contexts
from google.protobuf.timestamp_pb2 import Timestamp
from notification_common.access_log import ParamsInput, check_operation_filter
from notification_common.access_log.hooks import (
    grpc_default_operation_name,
    reported_operation_name,
    rest_default_operation_name,
)
from notification_common.config.common_settings import common_settings
from notification_common.config.observability_config import (
    ACCESS_LOG_EXCLUDED_PATHS,
)
from pydantic import ValidationError

from app.lib.limits import (
    MAX_BATCH_EVENTS,
    MAX_EVENT_TYPE_LENGTH,
    MAX_RESOURCE_ID_LENGTH,
)
from app.lib.observability.access_log_hooks import ACCESS_LOG_HOOKS
from app.main import GrpcServer
from app.rest.models import event_models
from app.rest.rest_server import RestServer, rest_server
from tests.conftest import OFF_GRAMMAR_TYPES

from nvidia.omniverse.notifications.publisher.v1beta import event_publisher_pb2
from nvidia.omniverse.notifications.publisher.v1beta.event_publisher_pb2 import (
    BatchPublishEventsRequest,
    Event,
    PublishEventRequest,
)

PUBLISH = "publish_event"
BATCH = "batch_publish_events"

# The only keys a record's params may hold.
EVENT_TYPE_KEY = "event_type"
RESOURCE_ID_KEY = "resource_id"

# A grammar-valid type that uses every character class the grammar allows:
# upper and lower case letters, a digit, ".", "_" and "-".
VALID_TYPE = "Storage.file_created-v2"
OTHER_VALID_TYPE = "storage.file.deleted"

# A type both APIs refuse for its grammar. The extractors still see it: the
# gRPC extractor runs before the servicer refuses the call.
OFF_GRAMMAR_TYPE = "a@b"

# The resource ID every event the tests build carries, unless a row sets
# another. It is recorded beside the type.
RESOURCE_ID = "/projects/q9v/scene.usd"

# The params of an event whose type is left out: its resource ID alone.
RESOURCE_PARAMS = {RESOURCE_ID_KEY: RESOURCE_ID}

# Values in the fields no record may carry. Every event the tests build carries
# them, so the exact-equality rows below, such as test_records_a_valid_type,
# also fail if an extractor copies any of those fields. occurred_at is a string
# only on REST; on gRPC it is a protobuf Timestamp.
MESSAGE_SENTINEL = "message-sentinel-q9v"
OCCURRED_AT_SENTINEL = "occurred-at-sentinel-q9v"

# Marks a field left out of the event a builder returns.
ABSENT = object()

# Types within the length limit that both APIs refuse, each recorded as no type
# at all: the empty type and the shared off-grammar table.
IN_LENGTH_REFUSED_TYPES = [pytest.param("", id="empty"), *OFF_GRAMMAR_TYPES]

# A character outside the Basic Multilingual Plane: one code point, which both
# APIs' length limits count as one character, but two UTF-16 code units, which
# the record writes as two six-character escapes, "\ud83d\ude00".
NON_BMP_CHARACTER = "\U0001f600"
NON_BMP_WRITTEN = 12

# A non-ASCII character inside the Basic Multilingual Plane, which the record
# writes as one six-character escape, "\u00e9"; and an ASCII character the
# record escapes with a backslash.
BMP_CHARACTER = "\u00e9"
BMP_WRITTEN = 6
QUOTE = '"'
QUOTE_WRITTEN = 2

# The longest resource ID a record holds, counted as the record writes it
# (json.dumps at its defaults, every non-ASCII character escaped), by the
# decider's ruling. The API's own limit, MAX_RESOURCE_ID_LENGTH, counts
# characters, so an ID the API accepts can be too long to record.
MAX_WRITTEN_RESOURCE_ID = 8192


def _with_type(event_type: str) -> dict:
    """The params of an event of a valid type with the default resource ID."""
    return {EVENT_TYPE_KEY: event_type, **RESOURCE_PARAMS}


def _rest_event(event_type: Any, resource_id: Any = RESOURCE_ID) -> dict:
    """Return a REST event of the given type and resource ID, carrying the
    sentinels; an `ABSENT` resource ID leaves the resource out."""
    resource = ABSENT if resource_id is ABSENT else {"resource_id": resource_id}
    return _rest_event_with_resource(event_type, resource)


def _rest_event_with_resource(event_type: Any, resource: Any) -> dict:
    """Return a REST event whose `resource` is the given JSON value, carrying
    the sentinels; an `ABSENT` resource is left out."""
    event = {
        EVENT_TYPE_KEY: event_type,
        "message": {"note": MESSAGE_SENTINEL},
        "occurred_at": OCCURRED_AT_SENTINEL,
    }
    if resource is not ABSENT:
        event["resource"] = resource
    return event


def _grpc_event(event_type: str, resource_id: Any = RESOURCE_ID) -> Event:
    """Return a gRPC event of the given type and resource ID, carrying the
    sentinels; an `ABSENT` resource ID leaves the resource unset."""
    event = Event(event_type=event_type, occurred_at=Timestamp(seconds=1729641600))
    if resource_id is not ABSENT:
        event.resource.resource_id = resource_id
    event.message.update({"note": MESSAGE_SENTINEL})
    return event


def _rest_call(operation: str, body: bytes) -> ParamsInput:
    """Return the extractor input of a REST request with the given body."""
    return ParamsInput(
        transport="REST",
        operation=operation,
        default_params={},
        message=None,
        body=body,
    )


def _grpc_call(operation: str, message: Any) -> ParamsInput:
    """Return the extractor input of a gRPC call with the given request."""
    return ParamsInput(
        transport="gRPC", operation=operation, default_params={}, message=message
    )


def _rest_body(key: str, value: Any) -> bytes:
    return json.dumps({key: value}).encode()


class Transport(NamedTuple):
    """How one transport builds an event and hands each publish operation to
    its extractor.

    `event` builds an event of a given type and resource ID; `single` builds a
    publish of one built event; `batch` builds a batch publish of the built
    events.
    """

    event: Callable[..., Any]
    single: Callable[[Any], ParamsInput]
    batch: Callable[[list], ParamsInput]


REST = Transport(
    event=_rest_event,
    single=lambda event: _rest_call(PUBLISH, _rest_body("event", event)),
    batch=lambda events: _rest_call(BATCH, _rest_body("events", events)),
)
GRPC = Transport(
    event=_grpc_event,
    single=lambda event: _grpc_call(PUBLISH, PublishEventRequest(event=event)),
    batch=lambda events: _grpc_call(BATCH, BatchPublishEventsRequest(events=events)),
)

TRANSPORTS = {"REST": REST, "gRPC": GRPC}


def _extract(call: ParamsInput) -> Any:
    """Run the extractor registered for the call's operation."""
    return ACCESS_LOG_HOOKS.params_extractors[call.operation](call)


def _batch_of(transport: Transport, event_types: list) -> ParamsInput:
    """A batch publish of one event per type, each with the default ID."""
    return transport.batch([transport.event(t) for t in event_types])


class EntryPoint(NamedTuple):
    """One publish entry point, for the rules that hold on all four.

    `params` returns the extractor's result for a call carrying one event of
    the given type and resource ID, and `params_of` for a call carrying one
    event already built; `expected` turns the params that event should get
    into the whole call's expected result (a mapping for a single publish, a
    list of one item for a batch).
    """

    transport: Transport
    wrap: Callable[[Transport, Any], ParamsInput]
    expected: Callable[[dict], Any]

    def params(self, event_type: Any, resource_id: Any = RESOURCE_ID) -> Any:
        return self.params_of(self.transport.event(event_type, resource_id))

    def params_of(self, event: Any) -> Any:
        return _extract(self.wrap(self.transport, event))


def _single(transport: Transport) -> EntryPoint:
    return EntryPoint(transport, lambda t, event: t.single(event), lambda p: p)


def _batch(transport: Transport) -> EntryPoint:
    return EntryPoint(transport, lambda t, event: t.batch([event]), lambda p: [p])


ENTRY_POINTS = {
    "REST publish_event": _single(REST),
    "REST batch_publish_events": _batch(REST),
    "gRPC publish_event": _single(GRPC),
    "gRPC batch_publish_events": _batch(GRPC),
}

# A REST body is parsed JSON, so its fields may arrive as any JSON value, which
# a gRPC message cannot carry; those rows are REST-only.
REST_ENTRY_POINTS = {
    name: entry for name, entry in ENTRY_POINTS.items() if name.startswith("REST")
}


def _entry_params(entry_points: dict) -> list:
    return [pytest.param(entry, id=name) for name, entry in entry_points.items()]


def _transport_params() -> list:
    return [pytest.param(t, id=name) for name, t in TRANSPORTS.items()]


@pytest.mark.parametrize("entry", _entry_params(ENTRY_POINTS))
class TestEventTypeParams:
    """An event's type is recorded only when both APIs accept it.

    That is a non-empty type of at most `MAX_EVENT_TYPE_LENGTH` characters of
    letters, digits, ".", "_" and "-". Any other type is left out, never
    truncated, and its event's resource ID is still recorded.
    """

    def test_records_a_valid_type(self, entry):
        assert entry.params(VALID_TYPE) == entry.expected(_with_type(VALID_TYPE))

    def test_records_a_type_of_exactly_the_maximum_length(self, entry):
        event_type = "a" * MAX_EVENT_TYPE_LENGTH

        assert entry.params(event_type) == entry.expected(_with_type(event_type))

    def test_omits_a_type_over_the_maximum_length(self, entry):
        # Catches truncation in place of omission, as well as no length check.
        event_type = "a" * (MAX_EVENT_TYPE_LENGTH + 1)

        assert entry.params(event_type) == entry.expected(RESOURCE_PARAMS)

    @pytest.mark.parametrize("event_type", IN_LENGTH_REFUSED_TYPES)
    def test_omits_a_type_off_the_grammar(self, entry, event_type):
        assert entry.params(event_type) == entry.expected(RESOURCE_PARAMS)

    def test_records_a_type_without_a_resource(self, entry):
        params = entry.params(VALID_TYPE, ABSENT)

        assert params == entry.expected({EVENT_TYPE_KEY: VALID_TYPE})


def _rest_model_accepts(event_type: str) -> bool:
    """Whether the REST API's event model accepts the type."""
    try:
        event_models.Event(
            event_type=event_type, message={}, occurred_at="2024-10-23T00:00:00Z"
        )
    except ValidationError:
        return False
    return True


class TestEventTypeParamsFollowTheRestModel:
    """A type is recorded exactly when the REST API's model accepts it.

    The gRPC extractor runs before the servicer validates anything, so it sees
    the types the servicer goes on to refuse. This keeps those out of the
    records while every type the API publishes is recorded. It fails if the
    check the extractors apply and the one the REST model enforces drift
    apart; the servicer's agreement with the REST model is pinned end to end
    by tests/integration_tests/test_event_type_grammar.py.
    """

    @pytest.mark.parametrize(
        "event_type",
        [
            pytest.param(VALID_TYPE, id="valid"),
            pytest.param("a" * MAX_EVENT_TYPE_LENGTH, id="maximum-length"),
            pytest.param("a" * (MAX_EVENT_TYPE_LENGTH + 1), id="over-maximum"),
            *IN_LENGTH_REFUSED_TYPES,
        ],
    )
    def test_records_a_type_exactly_when_the_model_accepts_it(self, event_type):
        recorded = EVENT_TYPE_KEY in _extract(GRPC.single(GRPC.event(event_type)))

        assert recorded == _rest_model_accepts(event_type)


@pytest.mark.parametrize("entry", _entry_params(REST_ENTRY_POINTS))
class TestEventTypeParamsOnRest:
    """A REST body is parsed JSON, so a type may arrive as any JSON value."""

    def test_omits_a_json_number_type(self, entry):
        assert entry.params(5) == entry.expected(RESOURCE_PARAMS)


@pytest.mark.parametrize("entry", _entry_params(ENTRY_POINTS))
class TestResourceIdParams:
    """An event's resource ID is recorded only when it is a non-empty string
    of at most `MAX_RESOURCE_ID_LENGTH` characters, checked apart from the
    type, and not too long as written (see `TestResourceIdWrittenLength`). Any
    other ID is left out, never truncated."""

    def test_records_an_id_of_exactly_the_maximum_length(self, entry):
        resource_id = "r" * MAX_RESOURCE_ID_LENGTH

        assert entry.params(VALID_TYPE, resource_id) == entry.expected(
            {EVENT_TYPE_KEY: VALID_TYPE, RESOURCE_ID_KEY: resource_id}
        )

    def test_omits_an_id_over_the_maximum_length(self, entry):
        # Catches truncation in place of omission, as well as no length check.
        params = entry.params(VALID_TYPE, "r" * (MAX_RESOURCE_ID_LENGTH + 1))

        assert params == entry.expected({EVENT_TYPE_KEY: VALID_TYPE})

    def test_omits_an_empty_id(self, entry):
        # An empty ID is the API's spelling of no resource.
        params = entry.params(VALID_TYPE, "")

        assert params == entry.expected({EVENT_TYPE_KEY: VALID_TYPE})

    def test_omits_an_absent_resource(self, entry):
        params = entry.params(VALID_TYPE, ABSENT)

        assert params == entry.expected({EVENT_TYPE_KEY: VALID_TYPE})

    def test_records_the_id_under_an_off_grammar_type(self, entry):
        # The two checks are independent: a type left out does not drop the
        # resource ID beside it.
        assert entry.params(OFF_GRAMMAR_TYPE) == entry.expected(RESOURCE_PARAMS)


@pytest.mark.parametrize("entry", _entry_params(REST_ENTRY_POINTS))
class TestResourceIdParamsOnRest:
    """A REST resource, and its ID, may arrive as any JSON value; only an
    object holding a string ID is read."""

    @pytest.mark.parametrize(
        "resource",
        [
            pytest.param(None, id="null"),
            pytest.param(RESOURCE_ID, id="string"),
            pytest.param(5, id="number"),
            pytest.param([RESOURCE_ID], id="array"),
            pytest.param({}, id="no-id"),
        ],
    )
    def test_omits_a_resource_that_holds_no_string_id(self, entry, resource):
        event = _rest_event_with_resource(VALID_TYPE, resource)

        assert entry.params_of(event) == entry.expected({EVENT_TYPE_KEY: VALID_TYPE})

    @pytest.mark.parametrize(
        "resource_id",
        [
            pytest.param(None, id="null"),
            pytest.param(5, id="number"),
            pytest.param(True, id="boolean"),
            pytest.param({"id": RESOURCE_ID}, id="object"),
        ],
    )
    def test_omits_a_non_string_id(self, entry, resource_id):
        params = entry.params(VALID_TYPE, resource_id)

        assert params == entry.expected({EVENT_TYPE_KEY: VALID_TYPE})


def _rest_model_accepts_resource_id(resource_id: Any) -> bool:
    """Whether the REST API's resource model accepts the ID."""
    try:
        event_models.EventResource(resource_id=resource_id)
    except ValidationError:
        return False
    return True


class WrittenLengthCase(NamedTuple):
    """A resource ID within the API's character limit, how many characters
    the record would write it as, and whether it is recorded."""

    resource_id: str
    written: int
    recorded: bool


# Every ID here is at most MAX_RESOURCE_ID_LENGTH characters, so only the
# written length decides. Each over-limit case is at most 8192 UTF-8 bytes and
# at most 8192 characters, so it fails a gate that counts bytes or characters
# in place of the written length, and each at-limit case fails a gate that is
# off by one.
WRITTEN_LENGTH_CASES = {
    "ascii-maximum-length": WrittenLengthCase(
        "r" * MAX_RESOURCE_ID_LENGTH, MAX_RESOURCE_ID_LENGTH, True
    ),
    "non-bmp-exactly-the-limit": WrittenLengthCase(
        NON_BMP_CHARACTER * 682 + "r" * 8, MAX_WRITTEN_RESOURCE_ID, True
    ),
    "non-bmp-one-over": WrittenLengthCase(
        NON_BMP_CHARACTER * 682 + "r" * 9, MAX_WRITTEN_RESOURCE_ID + 1, False
    ),
    # 683 characters and 2732 UTF-8 bytes, but 8196 written.
    "non-bmp-few-characters": WrittenLengthCase(
        NON_BMP_CHARACTER * 683, 683 * NON_BMP_WRITTEN, False
    ),
    # Accepted by the API at its own character limit, but 24576 written.
    "non-bmp-maximum-length": WrittenLengthCase(
        NON_BMP_CHARACTER * MAX_RESOURCE_ID_LENGTH,
        MAX_RESOURCE_ID_LENGTH * NON_BMP_WRITTEN,
        False,
    ),
    "bmp-exactly-the-limit": WrittenLengthCase(
        BMP_CHARACTER * 1365 + "r" * 2, MAX_WRITTEN_RESOURCE_ID, True
    ),
    "bmp-one-over": WrittenLengthCase(
        BMP_CHARACTER * 1365 + "r" * 3, MAX_WRITTEN_RESOURCE_ID + 1, False
    ),
    "escaped-ascii-exactly-the-limit": WrittenLengthCase(
        NON_BMP_CHARACTER * 682 + QUOTE * 4, MAX_WRITTEN_RESOURCE_ID, True
    ),
    "escaped-ascii-one-over": WrittenLengthCase(
        NON_BMP_CHARACTER * 682 + QUOTE * 4 + "r", MAX_WRITTEN_RESOURCE_ID + 1, False
    ),
}


def _written_length_params() -> list:
    return [pytest.param(case, id=name) for name, case in WRITTEN_LENGTH_CASES.items()]


class TestWrittenLengthCases:
    """Each case is as long as written as it says, and within the API's
    character limit, so the rows below test the boundary they claim to."""

    @pytest.mark.parametrize("case", _written_length_params())
    def test_case_is_as_declared(self, case):
        written = len(json.dumps(case.resource_id)) - 2

        assert (written, len(case.resource_id) <= MAX_RESOURCE_ID_LENGTH) == (
            case.written,
            True,
        )


@pytest.mark.parametrize("entry", _entry_params(ENTRY_POINTS))
class TestResourceIdWrittenLength:
    """A resource ID is recorded only when it is at most 8192 characters long
    as the record writes it, escapes included, whatever its length as sent.
    A longer one is left out, never truncated."""

    @pytest.mark.parametrize("case", _written_length_params())
    def test_records_an_id_only_within_the_written_limit(self, entry, case):
        # Exact equality, so a truncated ID fails as well as a recorded one.
        expected = {EVENT_TYPE_KEY: VALID_TYPE}
        if case.recorded:
            expected[RESOURCE_ID_KEY] = case.resource_id

        assert entry.params(VALID_TYPE, case.resource_id) == entry.expected(expected)


class TestResourceIdParamsFollowTheRestModel:
    """A non-empty resource ID within the written limit is recorded exactly
    when the REST API's model accepts it, on both transports.

    Two IDs the model accepts are left out of the records: the empty ID, the
    API's spelling of no resource, which `TestResourceIdParams` pins, and an
    ID too long as written, which `TestResourceIdWrittenLength` pins.
    """

    @pytest.mark.parametrize("transport", _transport_params())
    @pytest.mark.parametrize(
        "resource_id",
        [
            pytest.param(RESOURCE_ID, id="valid"),
            pytest.param("r" * MAX_RESOURCE_ID_LENGTH, id="maximum-length"),
            pytest.param("r" * (MAX_RESOURCE_ID_LENGTH + 1), id="over-maximum"),
            pytest.param(NON_BMP_CHARACTER * 682, id="non-bmp-within-written-limit"),
            pytest.param(
                NON_BMP_CHARACTER * (MAX_RESOURCE_ID_LENGTH + 1),
                id="non-bmp-over-maximum",
            ),
        ],
    )
    def test_records_an_id_exactly_when_the_model_accepts_it(
        self, transport, resource_id
    ):
        params = _extract(transport.single(transport.event(VALID_TYPE, resource_id)))

        assert (RESOURCE_ID_KEY in params) == _rest_model_accepts_resource_id(
            resource_id
        )

    @pytest.mark.parametrize(
        "resource_id",
        [pytest.param(None, id="null"), pytest.param(5, id="number")],
    )
    def test_records_a_non_string_id_exactly_when_the_model_accepts_it(
        self, resource_id
    ):
        # A non-string ID can only arrive in a REST body.
        params = _extract(REST.single(REST.event(VALID_TYPE, resource_id)))

        assert (RESOURCE_ID_KEY in params) == _rest_model_accepts_resource_id(
            resource_id
        )


@pytest.mark.parametrize("transport", _transport_params())
class TestBatchPublishEventsParams:
    """A batch within the cap unwinds into one item per event, in order.

    A batch over the cap gets a mapping instead, so the call writes one record.
    """

    def test_keeps_an_empty_placeholder_for_an_event_with_no_params(self, transport):
        # Dropping the placeholder would shift every later item's index off
        # its event's position.
        events = [
            transport.event(VALID_TYPE),
            transport.event(OFF_GRAMMAR_TYPE, ABSENT),
            transport.event(OTHER_VALID_TYPE),
        ]

        assert _extract(transport.batch(events)) == [
            _with_type(VALID_TYPE),
            {},
            _with_type(OTHER_VALID_TYPE),
        ]

    def test_records_each_event_s_own_resource_id(self, transport):
        events = [transport.event(VALID_TYPE, f"/item/{i}") for i in range(3)]

        assert [
            item[RESOURCE_ID_KEY] for item in _extract(transport.batch(events))
        ] == [
            "/item/0",
            "/item/1",
            "/item/2",
        ]

    def test_returns_one_item_per_event_at_the_cap(self, transport):
        params = _extract(_batch_of(transport, [VALID_TYPE] * MAX_BATCH_EVENTS))

        assert params == [_with_type(VALID_TYPE)] * MAX_BATCH_EVENTS

    def test_returns_a_mapping_over_the_cap(self, transport):
        # `{}`, not `[]`: a mapping writes one record for the whole call.
        params = _extract(_batch_of(transport, [VALID_TYPE] * (MAX_BATCH_EVENTS + 1)))

        assert params == {}

    def test_returns_an_empty_list_for_an_empty_batch(self, transport):
        assert _extract(transport.batch([])) == []


class TestBatchPublishEventsParamsOnRest:
    """A REST batch entry that is not an event object keeps its place."""

    def test_gives_a_non_object_entry_an_empty_placeholder(self):
        events = [_rest_event(VALID_TYPE), 5, "text", None, [], _rest_event(VALID_TYPE)]

        params = _extract(_rest_call(BATCH, _rest_body("events", events)))

        assert params == [
            _with_type(VALID_TYPE),
            {},
            {},
            {},
            {},
            _with_type(VALID_TYPE),
        ]


# REST bodies the extractors cannot read an event from. Each is returned empty
# params rather than raising; a REST extractor sees such a body only for a
# request whose handler was reached before its body was fully read.
MALFORMED_BODIES = {
    PUBLISH: {
        "empty": b"",
        "truncated": b"{",
        "not-utf-8": b"\xff\xfe",
        "array": b"[]",
        "string": b'"event"',
        "no-event": b"{}",
        "event-not-an-object": b'{"event": "text"}',
        "null-event": b'{"event": null}',
    },
    BATCH: {
        "empty": b"",
        "truncated": b"{",
        "not-utf-8": b"\xff\xfe",
        "array": b"[]",
        "string": b'"events"',
        "no-events": b"{}",
        "events-an-object": b'{"events": {"event_type": "a"}}',
        "events-a-string": b'{"events": "abc"}',
        "null-events": b'{"events": null}',
    },
}


class TestParamsOfAnUnreadableRequest:
    """The extractors never raise: what they cannot read yields empty params."""

    @pytest.mark.parametrize(
        ("operation", "body"),
        [
            pytest.param(operation, body, id=f"{operation}-{name}")
            for operation, bodies in MALFORMED_BODIES.items()
            for name, body in bodies.items()
        ],
    )
    def test_returns_empty_params_for_a_malformed_body(self, operation, body):
        assert _extract(_rest_call(operation, body)) == {}

    @pytest.mark.parametrize("operation", [PUBLISH, BATCH])
    def test_returns_empty_params_for_an_unreadable_message(self, operation):
        assert _extract(_grpc_call(operation, object())) == {}


class TestAccessLogHooks:
    """The hooks object both servers return."""

    def test_extracts_params_for_both_publish_operations(self):
        assert set(ACCESS_LOG_HOOKS.params_extractors) == {PUBLISH, BATCH}

    def test_caps_batch_items_at_the_api_batch_limit(self):
        assert dict(ACCESS_LOG_HOOKS.item_limits) == {BATCH: MAX_BATCH_EVENTS}

    def test_publishes_both_publish_operations(self):
        assert set(ACCESS_LOG_HOOKS.published_operations) == {PUBLISH, BATCH}

    @pytest.mark.parametrize(
        "field",
        ["operation_names", "redacted_params", "excluded_paths", "excluded_methods"],
    )
    def test_leaves_the_field_at_the_library_default(self, field):
        # The default operation names already match across the transports,
        # the extractors are allow-lists, and every non-business path and
        # method the service serves is already in the library's exclusions.
        assert list(getattr(ACCESS_LOG_HOOKS, field)) == []


def _recorded_rest_routes() -> list:
    """The REST app's served routes that write access records.

    The routes the library never records, its excluded paths and the hooks'
    own, are left out.
    """
    excluded = set(ACCESS_LOG_EXCLUDED_PATHS) | set(ACCESS_LOG_HOOKS.excluded_paths)
    return [
        route
        for route in iter_route_contexts(rest_server.routes)
        if route.path not in excluded
    ]


def _reported_rest_operation(route) -> str | None:
    """The operation name a REST route's records report."""
    return reported_operation_name(rest_default_operation_name(route), ACCESS_LOG_HOOKS)


def _served_rest_operations() -> set:
    """The operation names the REST app's recorded routes report."""
    return {_reported_rest_operation(route) for route in _recorded_rest_routes()}


def _served_grpc_operations() -> set:
    """The operation names the publishing service's gRPC methods report."""
    service = event_publisher_pb2.DESCRIPTOR.services_by_name["EventPublishingService"]
    return {
        reported_operation_name(
            grpc_default_operation_name(f"/{service.full_name}/{method.name}"),
            ACCESS_LOG_HOOKS,
        )
        for method in service.methods
    }


class TestPublishedOperationsAreServed:
    """The published set is exactly what the served operations report.

    The library does not check the set against what a server serves, so these
    rows do: an RPC or a route added without being published, or a published
    name no RPC or route reports, fails here. An unpublished name would be
    refused by the operation filter, so an operator could never filter it.
    """

    def test_rest_routes_report_the_published_operations(self):
        assert _served_rest_operations() == set(ACCESS_LOG_HOOKS.published_operations)

    def test_grpc_methods_report_the_published_operations(self):
        assert _served_grpc_operations() == set(ACCESS_LOG_HOOKS.published_operations)


def _operations(routes: list) -> list[tuple]:
    """Each route with each operation it serves, keyed by path and lower-case
    method as the OpenAPI document keys them (HEAD is never documented)."""
    return [
        (route, (route.path, method.lower()))
        for route in routes
        for method in route.methods - {"HEAD"}
    ]


def _documented_operation_ids(routes: list) -> dict:
    """The operationId the OpenAPI document gives each of the routes'
    operations; None for one it does not document or gives none."""
    paths = rest_server.openapi()["paths"]
    return {
        (path, method): paths.get(path, {}).get(method, {}).get("operationId")
        for _, (path, method) in _operations(routes)
    }


def _reported_operations(routes: list) -> dict:
    """The operation name the records of each of the routes' operations
    report."""
    return {key: _reported_rest_operation(route) for route, key in _operations(routes)}


class TestOperationIdsAreRecordedOperationNames:
    """Each recorded route's operationId is the operation name its records report.

    The shared access-log spec has a REST operation reuse its OpenAPI
    operationId as its operation name, so that a client generated from the
    document and an operator reading the records name the operation alike. The
    name is the one notification-common derives for the route, which reads the
    route's operation_id first, so a changed operation_id renames the records
    with it and passes here. This row fails when the records' name splits from
    the operationId: a rename through the hooks' operation_names, or the library
    no longer reading operation_id first. A changed operation_id fails
    TestOperationIds.test_declares_exactly_the_pinned_operation_ids in
    tests/app/rest/test_rest_server.py and TestPublishedOperationsAreServed.
    """

    def test_operation_ids_equal_the_reported_operation_names(self):
        routes = _recorded_rest_routes()
        assert _documented_operation_ids(routes) == _reported_operations(routes)


# Each list of the operation filter: its settings field and env var.
FILTER_LISTS = {
    "include": (
        "access_log_include_operations",
        "OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS",
    ),
    "exclude": (
        "access_log_exclude_operations",
        "OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS",
    ),
}

# Names the service does not publish: a made-up one, the discovery call's and
# the health route's, which the records never hold, and a published name in
# the gRPC method's spelling, as matching is exact.
UNPUBLISHED_NAMES = [
    "no_such_operation",
    "list_services",
    "health_check",
    "PublishEvent",
]


def _filter_list_params() -> list:
    return [pytest.param(setting, id=setting) for setting in FILTER_LISTS]


@pytest.fixture
def operation_filter(mocker):
    """Return a setter of the access-records switch and the filter's lists.

    The library reads them from `common_settings` when the check runs.
    """

    def _set(enabled: bool = True, **lists: list[str]) -> None:
        mocker.patch.object(common_settings, "access_log_enabled", enabled)
        for setting, (field, _) in FILTER_LISTS.items():
            mocker.patch.object(common_settings, field, lists.get(setting, []))

    return _set


def _check_at_startup() -> None:
    """Run the startup check with the hooks each of the service's servers
    returns, as `start_servers` runs it."""
    check_operation_filter(GrpcServer.access_log_hooks(), RestServer.access_log_hooks())


class TestOperationFilterAtStartup:
    """The service refuses to start on an operation filter it cannot apply.

    While access records are on, a list may name only published operations,
    and only one list may be set. While they are off, the lists are ignored.
    """

    @pytest.mark.parametrize("setting", _filter_list_params())
    @pytest.mark.parametrize("name", UNPUBLISHED_NAMES)
    def test_refuses_an_unpublished_name(self, operation_filter, setting, name):
        _, env = FILTER_LISTS[setting]
        operation_filter(**{setting: [PUBLISH, name]})
        message = f"{env} names operations this service does not publish: '{name}'."

        with pytest.raises(ValueError, match=re.escape(message)):
            _check_at_startup()

    def test_refuses_both_lists_set(self, operation_filter):
        operation_filter(include=[PUBLISH], exclude=[BATCH])

        with pytest.raises(ValueError, match="are both set; set at most one of them"):
            _check_at_startup()

    @pytest.mark.parametrize("setting", _filter_list_params())
    @pytest.mark.parametrize(
        "names",
        [
            pytest.param([PUBLISH], id=PUBLISH),
            pytest.param([BATCH], id=BATCH),
            pytest.param([PUBLISH, BATCH], id="both"),
        ],
    )
    def test_accepts_published_names(self, operation_filter, setting, names):
        operation_filter(**{setting: names})

        assert _check_at_startup() is None

    @pytest.mark.parametrize("setting", _filter_list_params())
    def test_accepts_an_unpublished_name_while_records_are_off(
        self, operation_filter, setting
    ):
        operation_filter(enabled=False, **{setting: ["no_such_operation"]})

        assert _check_at_startup() is None
