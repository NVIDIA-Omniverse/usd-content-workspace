# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for ``decode_dead_lettered_message``.

Covers the happy-path x-death / header / body decode plus the defensive
fallbacks. The decode never raises for a header-shape problem: a
missing/empty ``x-death``, an absent delivery count, a malformed timestamp,
or a non-list ``routing-keys`` each falls back to a sensible default, as does
a JSON body missing the optional triage fields. Nor does it raise for a body
the consume loops' shared parser rejects: such a body decodes to a
placeholder record that names the problem and the body's size, keeps the
header-derived fields, holds neither the body nor the parse exception, and
is never logged.

That is the decode's guarantee only. A body that parses into an object but
has missing or mistyped event fields decodes normally here, and can still
end the browse later, where the servicer converts it to an ``Event``; that
case is tracked separately.
"""

import dataclasses
import datetime
import json
import logging

import pytest

from app.lib.models.event_message import EventMessage
from app.lib.rabbitmq import dead_letter
from app.lib.rabbitmq.dead_letter import decode_dead_lettered_message
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ManageDeadLetteredEventsResponse,
)

_PROBLEM = ManageDeadLetteredEventsResponse.DeadLetteredEvent.UndecodableBody.Problem


class TestDecodeDeadLetteredMessage:
    """Tests for the pure x-death / header / body decode."""

    def test_decodes_reason_to_proto_enum_name(self, dead_lettered_message):
        decoded = decode_dead_lettered_message(dead_lettered_message)

        # The default fixture reports "rejected", which quorum queues use for
        # the delivery-limit / poison case -> DELIVERY_LIMIT.
        assert decoded.reason == "REASON_DELIVERY_LIMIT"

    def test_decodes_origin_queue(self, dead_lettered_message):
        decoded = decode_dead_lettered_message(dead_lettered_message)

        assert decoded.origin_queue == "origin-queue"

    def test_prefers_top_level_delivery_count(self, make_dead_lettered_message):
        message = make_dead_lettered_message(delivery_count=7, count=2)

        decoded = decode_dead_lettered_message(message)

        assert decoded.delivery_count == 7

    def test_decodes_dead_lettered_at_timestamp(self, dead_lettered_message):
        decoded = decode_dead_lettered_message(dead_lettered_message)

        assert decoded.dead_lettered_at == datetime.datetime.fromtimestamp(
            1700000000, tz=datetime.timezone.utc
        )

    def test_decodes_original_routing_keys(self, dead_lettered_message):
        decoded = decode_dead_lettered_message(dead_lettered_message)

        assert decoded.original_routing_keys == ["events.foo"]

    def test_decodes_event_type_from_body(self, dead_lettered_message):
        decoded = decode_dead_lettered_message(dead_lettered_message)

        assert decoded.event_type == "asset.updated"

    def test_decodes_resource_id_from_body(self, dead_lettered_message):
        decoded = decode_dead_lettered_message(dead_lettered_message)

        assert decoded.resource_id == "resource-123"

    def test_decodes_principal_identity_from_body(self, dead_lettered_message):
        decoded = decode_dead_lettered_message(dead_lettered_message)

        assert decoded.principal_identity == "user-abc"

    def test_decodes_full_body_payload(self, dead_lettered_message):
        decoded = decode_dead_lettered_message(dead_lettered_message)

        assert decoded.message["payload"] == {"key": "value"}


class TestDecodeMultiEntryXDeath:
    """The most-recent (first) x-death entry must be selected."""

    def test_selects_most_recent_reason(self, multi_entry_dead_lettered_message):
        decoded = decode_dead_lettered_message(multi_entry_dead_lettered_message)

        assert decoded.reason == "REASON_MAXLEN"

    def test_selects_most_recent_origin_queue(self, multi_entry_dead_lettered_message):
        decoded = decode_dead_lettered_message(multi_entry_dead_lettered_message)

        assert decoded.origin_queue == "newest-queue"

    def test_selects_most_recent_routing_keys(self, multi_entry_dead_lettered_message):
        decoded = decode_dead_lettered_message(multi_entry_dead_lettered_message)

        assert decoded.original_routing_keys == ["events.bar"]

    def test_selects_most_recent_timestamp(self, multi_entry_dead_lettered_message):
        decoded = decode_dead_lettered_message(multi_entry_dead_lettered_message)

        assert decoded.dead_lettered_at == datetime.datetime.fromtimestamp(
            1700000500, tz=datetime.timezone.utc
        )


class TestDecodeWithoutXDeath:
    """A message with no ``x-death`` header falls back to defaults."""

    def test_reason_is_unspecified(self, make_dead_lettered_message):
        message = make_dead_lettered_message()
        message.headers = {}

        decoded = decode_dead_lettered_message(message)

        assert decoded.reason == "REASON_UNSPECIFIED"

    def test_origin_queue_is_empty(self, make_dead_lettered_message):
        message = make_dead_lettered_message()
        message.headers = {}

        decoded = decode_dead_lettered_message(message)

        assert decoded.origin_queue == ""


class TestDecodeMissingDeliveryCount:
    """Absent ``x-delivery-count`` and ``count`` -> ``delivery_count == 0``."""

    def test_delivery_count_defaults_to_zero(self, make_dead_lettered_message):
        message = make_dead_lettered_message(delivery_count=None, count=None)

        decoded = decode_dead_lettered_message(message)

        assert decoded.delivery_count == 0


class TestDecodeMalformedTimestamp:
    """A missing or non-numeric ``time`` -> ``dead_lettered_at is None``."""

    def test_missing_time_yields_none(self, make_dead_lettered_message):
        message = make_dead_lettered_message(time=None)

        decoded = decode_dead_lettered_message(message)

        assert decoded.dead_lettered_at is None

    def test_non_numeric_time_yields_none(self, make_dead_lettered_message):
        message = make_dead_lettered_message(time="not-a-timestamp")

        decoded = decode_dead_lettered_message(message)

        assert decoded.dead_lettered_at is None


class TestDecodeNonListRoutingKeys:
    """A non-list ``routing-keys`` -> empty list."""

    def test_routing_keys_default_to_empty_list(self, make_dead_lettered_message):
        message = make_dead_lettered_message(routing_keys="events.foo")

        decoded = decode_dead_lettered_message(message)

        assert decoded.original_routing_keys == []


class TestDecodeBodyMissingFields:
    """A JSON body missing the optional triage fields -> empty strings."""

    def test_missing_resource_id_yields_empty_string(self, make_dead_lettered_message):
        body = {"event_type": "asset.updated", "principal_identity": "user-abc"}
        message = make_dead_lettered_message(body=body)

        decoded = decode_dead_lettered_message(message)

        assert decoded.resource_id == ""

    def test_missing_principal_identity_yields_empty_string(
        self, make_dead_lettered_message
    ):
        body = {"event_type": "asset.updated", "resource_id": "resource-123"}
        message = make_dead_lettered_message(body=body)

        decoded = decode_dead_lettered_message(message)

        assert decoded.principal_identity == ""


class TestDecodeNonTableXDeathEntry:
    """An ``x-death[0]`` that is not a dict falls back to defaults."""

    def test_reason_is_unspecified(self, make_dead_lettered_message):
        message = make_dead_lettered_message()
        message.headers = {"x-death": ["not-a-table"]}

        decoded = decode_dead_lettered_message(message)

        assert decoded.reason == "REASON_UNSPECIFIED"

    def test_origin_queue_is_empty(self, make_dead_lettered_message):
        message = make_dead_lettered_message()
        message.headers = {"x-death": ["not-a-table"]}

        decoded = decode_dead_lettered_message(message)

        assert decoded.origin_queue == ""


class TestDecodeDeliveryCountHeaderShapes:
    """Defensive resolution of the delivery-count headers."""

    def test_bool_top_level_count_is_skipped(self, make_dead_lettered_message):
        # A bool is an int subclass, but must not be read as a count: the
        # x-death count is used instead.
        message = make_dead_lettered_message(count=4)
        message.headers["x-delivery-count"] = True

        decoded = decode_dead_lettered_message(message)

        assert decoded.delivery_count == 4

    def test_string_top_level_count_is_parsed(self, make_dead_lettered_message):
        message = make_dead_lettered_message()
        message.headers["x-delivery-count"] = "9"

        decoded = decode_dead_lettered_message(message)

        assert decoded.delivery_count == 9

    def test_non_integer_string_count_falls_back_to_zero(
        self, make_dead_lettered_message
    ):
        # Both candidates are non-integer strings, so neither resolves and the
        # count falls back to 0.
        message = make_dead_lettered_message()
        message.headers["x-delivery-count"] = "not-a-number"
        message.headers["x-death"][0]["count"] = "also-bad"

        decoded = decode_dead_lettered_message(message)

        assert decoded.delivery_count == 0


class TestDecodeDeadLetteredAtShapes:
    """Defensive normalization of ``x-death[0]['time']``."""

    def test_datetime_time_is_returned_as_is(self, make_dead_lettered_message):
        stamp = datetime.datetime(2024, 1, 2, tzinfo=datetime.timezone.utc)
        message = make_dead_lettered_message(time=stamp)

        decoded = decode_dead_lettered_message(message)

        assert decoded.dead_lettered_at == stamp

    def test_bool_time_yields_none(self, make_dead_lettered_message):
        # A bool is an int subclass; it must not be read as an epoch.
        message = make_dead_lettered_message(time=True)

        decoded = decode_dead_lettered_message(message)

        assert decoded.dead_lettered_at is None

    def test_out_of_range_epoch_time_yields_none(self, make_dead_lettered_message):
        # An epoch so large that fromtimestamp raises OverflowError/OSError
        # must fall back to None rather than crash the stream.
        message = make_dead_lettered_message(time=10**20)

        decoded = decode_dead_lettered_message(message)

        assert decoded.dead_lettered_at is None


#: Deeper than the interpreter's recursion limit, so the JSON parser raises
#: ``RecursionError`` before it reaches the end of the body.
_NESTING_PAST_THE_RECURSION_LIMIT = 100_000

#: More digits than the interpreter's default integer string limit (4300).
_DIGITS_PAST_THE_INT_LIMIT = 5_000

#: Bodies the shared parser cannot decode into an event, with the problem
#: each one is reported as. The JSON ``\u`` escapes are spelled in raw bytes,
#: so each is the six characters a publisher would send. The invalid-string
#: cases and two of the parser-limit cases sit inside a JSON object, the
#: shapes a top-level "is it an object?" check alone would miss.
_UNDECODABLE_BODIES = [
    pytest.param(b"\xff\xfe", _PROBLEM.PROBLEM_NOT_UTF8, id="not_utf8"),
    pytest.param(
        '{"a": 1}'.encode("utf-16"), _PROBLEM.PROBLEM_NOT_UTF8, id="utf16_with_bom"
    ),
    pytest.param(b"not json", _PROBLEM.PROBLEM_NOT_JSON, id="not_json"),
    pytest.param(b"", _PROBLEM.PROBLEM_NOT_JSON, id="empty"),
    pytest.param(
        b'{"a": ' + b"1" * _DIGITS_PAST_THE_INT_LIMIT + b"}",
        _PROBLEM.PROBLEM_PARSER_LIMIT,
        id="integer_past_the_digit_limit",
    ),
    pytest.param(
        b"[" * _NESTING_PAST_THE_RECURSION_LIMIT,
        _PROBLEM.PROBLEM_PARSER_LIMIT,
        id="nesting_past_the_recursion_limit",
    ),
    pytest.param(
        b'{"a": '
        + b"[" * _NESTING_PAST_THE_RECURSION_LIMIT
        + b"]" * _NESTING_PAST_THE_RECURSION_LIMIT
        + b"}",
        _PROBLEM.PROBLEM_PARSER_LIMIT,
        id="nesting_past_the_recursion_limit_inside_an_object",
    ),
    pytest.param(b"[1]", _PROBLEM.PROBLEM_NOT_AN_OBJECT, id="array"),
    pytest.param(b"null", _PROBLEM.PROBLEM_NOT_AN_OBJECT, id="null"),
    pytest.param(
        rb'{"a": "\ud800"}', _PROBLEM.PROBLEM_INVALID_STRING, id="lone_surrogate"
    ),
    pytest.param(
        rb'{"\ud800": 1}',
        _PROBLEM.PROBLEM_INVALID_STRING,
        id="lone_surrogate_in_a_key",
    ),
]

#: The same bodies without their expected problem, for the tests that hold
#: for every undecodable shape.
_UNDECODABLE_BODIES_ONLY = [
    pytest.param(param.values[0], id=param.id) for param in _UNDECODABLE_BODIES
]

#: A token each body in ``_MARKED_UNDECODABLE_BODIES`` carries, so a record
#: that kept any part of the body, as bytes or as text, can be caught.
_BODY_MARKER = "body-marker-3f9c1e"

#: One body per problem that carries ``_BODY_MARKER`` where the parse error's
#: message or attributes would quote it.
_MARKED_UNDECODABLE_BODIES = [
    pytest.param(b"\xff" + _BODY_MARKER.encode(), id="not_utf8"),
    pytest.param(_BODY_MARKER.encode(), id="not_json"),
    pytest.param(b'["' + _BODY_MARKER.encode() + b'"]', id="array"),
    pytest.param(b'{"' + _BODY_MARKER.encode() + rb'": "\ud800"}', id="lone_surrogate"),
    pytest.param(
        b'{"'
        + _BODY_MARKER.encode()
        + b'": '
        + b"1" * _DIGITS_PAST_THE_INT_LIMIT
        + b"}",
        id="integer_past_the_digit_limit",
    ),
]


def _leaves(value):
    """Every non-container value in ``value``, dict keys included."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(key)
            yield from _leaves(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _leaves(item)
    else:
        yield value


def _with_body(make_dead_lettered_message, body):
    """A default dead-lettered message whose body is ``body``, as raw bytes."""
    message = make_dead_lettered_message()
    message.body = body
    return message


class TestDecodeUndecodableBody:
    """
    A body the shared parser cannot decode into an event decodes to a
    placeholder record rather than raising, so the browse can show the dead
    letter and track it.
    """

    @pytest.mark.parametrize("body, expected_problem", _UNDECODABLE_BODIES)
    def test_names_the_proto_problem(
        self, make_dead_lettered_message, body, expected_problem
    ):
        # Compared by the proto enum's own name, so a spelling the servicer's
        # ``Problem.Value`` lookup would reject fails here too.
        message = _with_body(make_dead_lettered_message, body)

        decoded = decode_dead_lettered_message(message)

        assert decoded.undecodable_problem == _PROBLEM.Name(expected_problem)

    @pytest.mark.parametrize("body", _UNDECODABLE_BODIES_ONLY)
    def test_reports_the_body_size_in_bytes(self, make_dead_lettered_message, body):
        message = _with_body(make_dead_lettered_message, body)

        decoded = decode_dead_lettered_message(message)

        assert decoded.body_size_bytes == len(body)

    @pytest.mark.parametrize("body", _UNDECODABLE_BODIES_ONLY)
    def test_still_decodes_the_reason(self, make_dead_lettered_message, body):
        message = _with_body(make_dead_lettered_message, body)

        decoded = decode_dead_lettered_message(message)

        assert decoded.reason == "REASON_DELIVERY_LIMIT"

    @pytest.mark.parametrize("body", _UNDECODABLE_BODIES_ONLY)
    def test_still_decodes_the_origin_queue(self, make_dead_lettered_message, body):
        message = _with_body(make_dead_lettered_message, body)

        decoded = decode_dead_lettered_message(message)

        assert decoded.origin_queue == "origin-queue"

    @pytest.mark.parametrize("body", _UNDECODABLE_BODIES_ONLY)
    def test_still_decodes_the_delivery_count(self, make_dead_lettered_message, body):
        message = make_dead_lettered_message(delivery_count=7)
        message.body = body

        decoded = decode_dead_lettered_message(message)

        assert decoded.delivery_count == 7

    @pytest.mark.parametrize("body", _UNDECODABLE_BODIES_ONLY)
    def test_still_decodes_the_dead_lettered_at_timestamp(
        self, make_dead_lettered_message, body
    ):
        message = _with_body(make_dead_lettered_message, body)

        decoded = decode_dead_lettered_message(message)

        assert decoded.dead_lettered_at == datetime.datetime.fromtimestamp(
            1700000000, tz=datetime.timezone.utc
        )

    @pytest.mark.parametrize("body", _UNDECODABLE_BODIES_ONLY)
    def test_still_decodes_the_original_routing_keys(
        self, make_dead_lettered_message, body
    ):
        message = _with_body(make_dead_lettered_message, body)

        decoded = decode_dead_lettered_message(message)

        assert decoded.original_routing_keys == ["events.foo"]

    @pytest.mark.parametrize("body", _UNDECODABLE_BODIES_ONLY)
    def test_leaves_the_body_derived_fields_empty(
        self, make_dead_lettered_message, body
    ):
        message = _with_body(make_dead_lettered_message, body)

        decoded = decode_dead_lettered_message(message)

        assert (
            decoded.event_type,
            decoded.resource_id,
            decoded.principal_identity,
            decoded.message,
        ) == ("", "", "", {})

    @pytest.mark.parametrize("body", _MARKED_UNDECODABLE_BODIES)
    def test_the_decode_logs_nothing_quoting_the_body(
        self, make_dead_lettered_message, body, caplog
    ):
        # The browse never logs a body, at any level.
        message = _with_body(make_dead_lettered_message, body)

        with caplog.at_level(logging.DEBUG, logger=dead_letter.logger.name):
            decode_dead_lettered_message(message)

        assert _BODY_MARKER not in caplog.text

    @pytest.mark.parametrize("body", _MARKED_UNDECODABLE_BODIES)
    def test_the_decode_writes_no_log_record(
        self, make_dead_lettered_message, body, caplog
    ):
        # Stricter than the text check: with a full x-death there is no
        # header fallback to log either, so an undecodable body is decoded
        # without a single record, at any level.
        message = _with_body(make_dead_lettered_message, body)

        with caplog.at_level(logging.DEBUG, logger=dead_letter.logger.name):
            decode_dead_lettered_message(message)

        assert [r for r in caplog.records if r.name == dead_letter.logger.name] == []

    @pytest.mark.parametrize("body", _MARKED_UNDECODABLE_BODIES)
    def test_no_field_quotes_the_body(self, make_dead_lettered_message, body):
        # The record reaches the servicer and the stream; a field that kept
        # the body, or the parse error's text quoting it, would put the body
        # where the browse promises it never goes.
        message = _with_body(make_dead_lettered_message, body)

        decoded = decode_dead_lettered_message(message)

        assert _BODY_MARKER not in repr(decoded)

    @pytest.mark.parametrize("body", _MARKED_UNDECODABLE_BODIES)
    def test_no_field_holds_bytes_or_an_exception(
        self, make_dead_lettered_message, body
    ):
        # A kept exception need not show in a repr, but its ``.doc`` or
        # ``.object`` holds the whole body. Walked into containers, so one
        # tucked inside ``message`` is caught too.
        message = _with_body(make_dead_lettered_message, body)

        decoded = decode_dead_lettered_message(message)

        offending = [
            value
            for f in dataclasses.fields(decoded)
            for value in _leaves(getattr(decoded, f.name))
            if isinstance(value, (bytes, bytearray, memoryview, BaseException))
        ]
        assert offending == []

    def test_an_unnamed_value_error_subclass_is_unspecified(
        self, make_dead_lettered_message, mocker
    ):
        # Only a PLAIN ValueError is the digit-limit case. A ValueError
        # subclass the map does not name must not be reported as a parser
        # limit, which a plain issubclass(ValueError) match would do.
        mocker.patch.object(
            EventMessage,
            "from_body",
            side_effect=UnicodeTranslateError("x", 0, 1, "untranslatable"),
        )

        decoded = decode_dead_lettered_message(make_dead_lettered_message())

        assert decoded.undecodable_problem == _PROBLEM.Name(
            _PROBLEM.PROBLEM_UNSPECIFIED
        )


class TestDecodeUndecodableBodyWithoutXDeath:
    """
    An undecodable body published straight to the dead-letter exchange
    carries no ``x-death``: the placeholder takes the header defaults.
    """

    @pytest.fixture
    def decoded(self, make_dead_lettered_message):
        message = _with_body(make_dead_lettered_message, b"\xff\xfe")
        message.headers = {}
        return decode_dead_lettered_message(message)

    def test_reason_is_unspecified(self, decoded):
        assert decoded.reason == "REASON_UNSPECIFIED"

    def test_origin_queue_is_an_empty_string(self, decoded):
        # A string, never None: the browse caches it for REPLAY, and a None
        # there reads as an unknown tag, so the refusal would be skipped.
        assert decoded.origin_queue == ""

    def test_dead_lettered_at_is_none(self, decoded):
        assert decoded.dead_lettered_at is None

    def test_the_problem_is_still_named(self, decoded):
        assert decoded.undecodable_problem == _PROBLEM.Name(_PROBLEM.PROBLEM_NOT_UTF8)


class TestDecodeDecodableBodyIsNotAPlaceholder:
    """The control arm: a body that decodes is not marked undecodable."""

    def test_undecodable_problem_is_none(self, dead_lettered_message):
        decoded = decode_dead_lettered_message(dead_lettered_message)

        assert decoded.undecodable_problem is None

    def test_reports_the_body_size_in_bytes(self, make_dead_lettered_message):
        body = json.dumps(
            {"event_type": "asset.updated", "é": "multi-byte"}, ensure_ascii=False
        )
        message = _with_body(make_dead_lettered_message, body.encode("utf-8"))

        decoded = decode_dead_lettered_message(message)

        # Bytes, not characters: the body holds a two-byte character.
        assert decoded.body_size_bytes == len(body.encode("utf-8"))
